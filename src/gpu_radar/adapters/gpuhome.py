"""Read-only adapter for RiverMind / GpuHome (智川云 gpuhome.cc) public GPU market API.

Verified against gpuhome.cc public read-only endpoints (no login or cookies required):
- GET https://gpuhome.cc/api/v1/data_center/tag?d_type=all -> datacenter ID to name map
- GET https://gpuhome.cc/api/v1/products/list -> live GPU products, per-DC SKUs,
  exact machine availability (`nodes_left`, S3) and hourly CNY cents price (P2).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Final
from urllib.parse import urljoin, urlsplit

import httpx

from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery, ReadOnlyAdapter
from gpu_radar.core.models import (
    AccessMode,
    Availability,
    ExtraCosts,
    GPUOffer,
    PriceBasis,
    PriceLevel,
    StockLevel,
)
from gpu_radar.core.money import micro

GPUHOME_PROVIDER: Final[str] = "gpuhome"
GPUHOME_PRODUCT: Final[str] = "gpuhome_gpu"
GPUHOME_ENDPOINT: Final[str] = "/api/v1/products/list"
GPUHOME_BASE_URL: Final[str] = "https://gpuhome.cc"
GPUHOME_PRODUCTS_URL: Final[str] = "https://gpuhome.cc/api/v1/products/list"
GPUHOME_DATACENTERS_URL: Final[str] = "https://gpuhome.cc/api/v1/data_center/tag?d_type=all"
GPUHOME_MARKET_URL: Final[str] = "https://gpuhome.cc/market"
GPUHOME_DEFAULT_TTL_SECONDS: Final[int] = 180
GPUHOME_DC_CACHE_TTL_SECONDS: Final[int] = 1800
GPUHOME_MINIMUM_CHARGE: Final[Decimal] = Decimal("0.01")
GPUHOME_DISK_NOTE: Final[str] = "含默认系统盘/数据盘与常规网络，扩容与超额文件存储另计"

MAX_JSON_BYTES: Final[int] = 4 * 1024 * 1024
MAX_JSON_DEPTH: Final[int] = 32
MAX_LABEL_LEN: Final[int] = 128
MAX_GPU_COUNT: Final[int] = 1024
MAX_DATACENTERS: Final[int] = 512
MAX_PRODUCTS: Final[int] = 512
MAX_SKUS: Final[int] = 2048
_GIB: Final[int] = 1024 * 1024 * 1024
_CENTS_DIVISOR: Final[Decimal] = Decimal(100)

_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset(
    {"gpuhome.cc", "www.gpuhome.cc", "gpuhome.cc:443", "www.gpuhome.cc:443"}
)
_PRODUCTS_PATH: Final[str] = "/api/v1/products/list"
_DATACENTERS_PATH: Final[str] = "/api/v1/data_center/tag"
_ALLOWED_PATHS: Final[frozenset[str]] = frozenset({_PRODUCTS_PATH, _DATACENTERS_PATH})
_ENDPOINT_QUERIES: Final[dict[str, str]] = {
    _PRODUCTS_PATH: "",
    _DATACENTERS_PATH: "d_type=all",
}
_INCLUDED_EXTRAS: Final[ExtraCosts] = ExtraCosts(
    included_items=frozenset({"disk_cost", "network_cost", "image_cost", "one_off_cost"})
)
_MODEL_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:NVIDIA\s+)?(?:GeForce\s+|Tesla\s+)?",
    re.IGNORECASE,
)


def default_gpuhome_query(region: str = "all") -> OfferQuery:
    """Build the canonical public query key for GpuHome GPU market listings."""
    return OfferQuery(
        product=GPUHOME_PRODUCT,
        credential_scope="public",
        region=region,
        endpoint=GPUHOME_ENDPOINT,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _allowed_url(url: str, *, expected_path: str | None = None) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if not (
        url.isascii()
        and all(32 < ord(c) < 127 for c in url)
        and parts.scheme == "https"
        and parts.netloc.lower() in _ALLOWED_HOSTS
        and "#" not in url
    ):
        return False
    if expected_path is not None and parts.path != expected_path:
        return False
    expected_query = _ENDPOINT_QUERIES.get(parts.path)
    if expected_query is None:
        return False
    if expected_query == "":
        return "?" not in url and parts.query == ""
    return parts.query == expected_query


def _parse_retry_after(header_value: str | None, now: datetime) -> int | None:
    value = (header_value or "").strip()
    if value.isascii() and value.isdigit():
        digits = value.lstrip("0") or "0"
        return int(digits) if len(digits) <= 12 else 10**12
    try:
        at = parsedate_to_datetime(value)
        return max(0, ceil((at - now).total_seconds()))
    except (ValueError, OverflowError, TypeError):
        return None


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, object] = {}
    for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(key, str):
            return None
        result[key] = item  # pyright: ignore[reportUnknownArgumentType]
    return result


def _as_list(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return list(value)  # pyright: ignore[reportUnknownArgumentType]


def _as_str(value: object, *, max_len: int = MAX_LABEL_LEN) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > max_len:
            return None
        return stripped
    return None


def _check_json_depth(text: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Reject deeply nested JSON before parsing (O(n), zero recursion)."""
    depth = 0
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise ValueError("JSON nesting depth exceeded")
        elif ch in "}]":
            depth = max(0, depth - 1)


def _as_exact_int(value: object) -> int | None:
    if type(value) is int:
        return value
    return None


def _optional_exact_int(
    mapping: dict[str, object], key: str, *, status_code: int
) -> tuple[bool, int | None]:
    """Distinguish absent/null from malformed non-integer values (never silently fall back)."""
    if key not in mapping or mapping[key] is None:
        return False, None
    val = mapping[key]
    if type(val) is int:
        return True, val
    raise AdapterError(status_code=status_code)


def normalize_gpuhome_gpu(raw_name: str) -> str:
    """Normalize GpuHome GPU labels while preserving meaningful variants (48G, Lite, SXM4)."""
    cleaned = " ".join(raw_name.strip().split())
    cleaned = _MODEL_PREFIX_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def _bytes_to_gb(raw_bytes: int | None) -> int | None:
    """Convert raw byte capacity to conservative whole GiB (floor); < 1 GiB returns None."""
    if raw_bytes is None or raw_bytes <= 0:
        return None
    gib = raw_bytes // _GIB
    return gib if gib > 0 else None


def _build_digest(
    *,
    datacenter_id: int,
    sku_id: int,
    sku_code: str | None,
    gpu_name: str,
    gpu_count: int,
    vram_bytes: int,
    cpu_per_gpu: int | None,
    mem_per_gpu: int | None,
    sys_disk_size: int | None,
    data_disk_size: int | None,
) -> str:
    payload = {
        "datacenter_id": datacenter_id,
        "sku_id": sku_id,
        "sku_code": sku_code,
        "gpu_name": gpu_name,
        "gpu_count": gpu_count,
        "vram_bytes": vram_bytes,
        "cpu_per_gpu": cpu_per_gpu,
        "mem_per_gpu": mem_per_gpu,
        "sys_disk_size": sys_disk_size,
        "data_disk_size": data_disk_size,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def parse_gpuhome_datacenters(
    payload: dict[str, object], *, status_code: int = 200
) -> dict[int, str]:
    """Parse `/api/v1/data_center/tag?d_type=all` into `{datacenter_id: name}`."""
    if _as_exact_int(payload.get("code")) != 0:
        raise AdapterError(status_code=status_code)
    items = _as_list(payload.get("data"))
    if items is None or len(items) > MAX_DATACENTERS:
        raise AdapterError(status_code=status_code)
    result: dict[int, str] = {}
    for entry in items:
        row = _as_dict(entry)
        if row is None:
            raise AdapterError(status_code=status_code)
        dc_id = _as_exact_int(row.get("data_center_id"))
        dc_name = _as_str(row.get("data_center_name"))
        if dc_id is None or dc_id < 0 or dc_name is None:
            raise AdapterError(status_code=status_code)
        result[dc_id] = dc_name
    return result


def parse_gpuhome_products(
    payload: dict[str, object],
    *,
    datacenters: dict[int, str],
    fetched_at: datetime,
    ttl_seconds: int = GPUHOME_DEFAULT_TTL_SECONDS,
    status_code: int = 200,
) -> tuple[GPUOffer, ...]:
    """Parse `/api/v1/products/list` into verified `PUBLIC × S3 × P2` GPUOffer tuples."""
    if fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must have a timezone")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    if _as_exact_int(payload.get("code")) != 0:
        raise AdapterError(status_code=status_code)

    products = _as_list(payload.get("data"))
    if products is None or len(products) > MAX_PRODUCTS:
        raise AdapterError(status_code=status_code)

    expires_at = fetched_at + timedelta(seconds=ttl_seconds)
    offers: list[GPUOffer] = []
    seen_skus = 0

    for raw_product in products:
        product = _as_dict(raw_product)
        if product is None:
            raise AdapterError(status_code=status_code)

        gpu_name_raw = _as_str(product.get("gpu_name"))
        vram_bytes = _as_exact_int(product.get("gpu_memory"))
        if gpu_name_raw is None or vram_bytes is None or vram_bytes < 0:
            raise AdapterError(status_code=status_code)
        # Pure CPU instances carry gpu_memory == 0; exclude them from GPU market rankings.
        if vram_bytes == 0:
            continue

        gpu_model_norm = normalize_gpuhome_gpu(gpu_name_raw)
        if not gpu_model_norm:
            raise AdapterError(status_code=status_code)

        vram_gb = _bytes_to_gb(vram_bytes)
        _, sys_disk_bytes = _optional_exact_int(product, "sys_disk_size", status_code=status_code)
        _, data_disk_bytes = _optional_exact_int(product, "data_disk_size", status_code=status_code)
        if (sys_disk_bytes is not None and sys_disk_bytes < 0) or (
            data_disk_bytes is not None and data_disk_bytes < 0
        ):
            raise AdapterError(status_code=status_code)
        total_disk_bytes = (sys_disk_bytes or 0) + (data_disk_bytes or 0)
        disk_gb = _bytes_to_gb(total_disk_bytes) if total_disk_bytes > 0 else None
        _, product_price_cents = _optional_exact_int(
            product, "current_price", status_code=status_code
        )
        _, product_cpu = _optional_exact_int(product, "cpu_per_gpu", status_code=status_code)
        _, product_mem = _optional_exact_int(product, "mem_per_gpu", status_code=status_code)
        _, product_gpu_num = _optional_exact_int(product, "gpu_num", status_code=status_code)
        if (
            (product_price_cents is not None and product_price_cents < 0)
            or (product_cpu is not None and product_cpu < 0)
            or (product_mem is not None and product_mem < 0)
            or (product_gpu_num is not None and product_gpu_num <= 0)
        ):
            raise AdapterError(status_code=status_code)

        skus = _as_list(product.get("product_skus"))
        if skus is None:
            raise AdapterError(status_code=status_code)

        for raw_sku in skus:
            seen_skus += 1
            if seen_skus > MAX_SKUS:
                raise AdapterError(status_code=status_code)
            sku = _as_dict(raw_sku)
            if sku is None:
                raise AdapterError(status_code=status_code)

            sku_id = _as_exact_int(sku.get("gpu_sku_id"))
            sku_code = _as_str(sku.get("gpu_sku_code"))
            dc_id = _as_exact_int(sku.get("datacenter_id"))
            sku_gpu_present, sku_gpu_num = _optional_exact_int(
                sku, "gpu_num", status_code=status_code
            )
            gpu_count = sku_gpu_num if sku_gpu_present else product_gpu_num
            nodes_left = _as_exact_int(sku.get("nodes_left"))
            sku_price_present, sku_price_cents = _optional_exact_int(
                sku, "current_price", status_code=status_code
            )
            if sku_price_present:
                price_cents = sku_price_cents
            elif (
                product_price_cents is not None
                and product_gpu_num is not None
                and gpu_count == product_gpu_num
            ):
                # Inherit parent price only when SKU price is absent and card count matches parent.
                price_cents = product_price_cents
            else:
                price_cents = None

            if (
                sku_id is None
                or sku_id < 0
                or dc_id is None
                or dc_id < 0
                or gpu_count is None
                or gpu_count <= 0
                or gpu_count > MAX_GPU_COUNT
                or nodes_left is None
                or nodes_left < 0
                or price_cents is None
                or price_cents < 0
            ):
                raise AdapterError(status_code=status_code)

            hourly_total = Decimal(price_cents) / _CENTS_DIVISOR
            try:
                micro(hourly_total)
            except ValueError:
                raise AdapterError(status_code=status_code) from None

            per_gpu_raw = hourly_total / Decimal(gpu_count)
            try:
                micro(per_gpu_raw)
                per_gpu_hourly: Decimal | None = per_gpu_raw
            except ValueError:
                per_gpu_hourly = None

            sku_cpu_present, sku_cpu = _optional_exact_int(
                sku, "cpu_per_gpu", status_code=status_code
            )
            cpu_per_gpu = sku_cpu if sku_cpu_present else product_cpu
            sku_mem_present, sku_mem = _optional_exact_int(
                sku, "mem_per_gpu", status_code=status_code
            )
            mem_per_gpu = sku_mem if sku_mem_present else product_mem
            if (cpu_per_gpu is not None and cpu_per_gpu < 0) or (
                mem_per_gpu is not None and mem_per_gpu < 0
            ):
                raise AdapterError(status_code=status_code)

            total_cpu = f"{cpu_per_gpu * gpu_count}C" if cpu_per_gpu and cpu_per_gpu > 0 else None
            total_ram_gb = (
                _bytes_to_gb(mem_per_gpu * gpu_count) if mem_per_gpu and mem_per_gpu > 0 else None
            )
            region = datacenters.get(dc_id, f"dc-{dc_id}")
            availability = Availability.AVAILABLE if nodes_left > 0 else Availability.UNAVAILABLE
            digest = _build_digest(
                datacenter_id=dc_id,
                sku_id=sku_id,
                sku_code=sku_code,
                gpu_name=gpu_name_raw,
                gpu_count=gpu_count,
                vram_bytes=vram_bytes,
                cpu_per_gpu=cpu_per_gpu,
                mem_per_gpu=mem_per_gpu,
                sys_disk_size=sys_disk_bytes,
                data_disk_size=data_disk_bytes,
            )

            try:
                offer = GPUOffer(
                    provider=GPUHOME_PROVIDER,
                    product=GPUHOME_PRODUCT,
                    account_id=None,
                    region=region,
                    zone=f"dc-{dc_id}",
                    offer_id=f"gpuhome:{sku_id}",
                    machine_id=None,
                    config_hash=f"gpuhome-v1:{digest}",
                    access_mode=AccessMode.PUBLIC,
                    stock_level=StockLevel.S3,
                    price_level=PriceLevel.P2,
                    availability=availability,
                    available_count=nodes_left,
                    count_unit="machine",
                    same_host=True,
                    gpu_model_norm=gpu_model_norm,
                    vram_gb=vram_gb,
                    gpu_count=gpu_count,
                    cpu=total_cpu,
                    ram_gb=total_ram_gb,
                    disk_gb=disk_gb,
                    currency="CNY",
                    billing_type="on_demand",
                    price_basis=PriceBasis.PER_MACHINE,
                    raw_price=hourly_total,
                    billing_granularity=1,
                    minimum_duration=0,
                    minimum_charge=GPUHOME_MINIMUM_CHARGE,
                    price_cny_per_gpu_hour=per_gpu_hourly,
                    total_cny_per_hour=hourly_total,
                    setup_time_estimate=0,
                    extra_costs=_INCLUDED_EXTRAS,
                    stock_expires_at=expires_at,
                    price_expires_at=expires_at,
                    fetched_at=fetched_at,
                    expires_at=expires_at,
                    disk_note=GPUHOME_DISK_NOTE,
                    deep_link=GPUHOME_MARKET_URL,
                )
            except Exception as exc:
                raise AdapterError(status_code=status_code) from exc
            offers.append(offer)

    return tuple(offers)


class GpuhomeAdapter(ReadOnlyAdapter):
    """Public, no-login read-only adapter for RiverMind / GpuHome GPU market listings."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        products_url: str = GPUHOME_PRODUCTS_URL,
        datacenters_url: str = GPUHOME_DATACENTERS_URL,
        ttl_seconds: int = GPUHOME_DEFAULT_TTL_SECONDS,
        dc_cache_ttl_seconds: int = GPUHOME_DC_CACHE_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if ttl_seconds <= 0 or dc_cache_ttl_seconds <= 0:
            raise ValueError("TTL values must be positive")
        self._client = client
        self._products_url = products_url
        self._datacenters_url = datacenters_url
        self._ttl_seconds = ttl_seconds
        self._dc_cache_ttl_seconds = dc_cache_ttl_seconds
        self._clock = clock
        self._dc_cache: tuple[dict[int, str], datetime] | None = None

    async def _get_json(self, initial_url: str, *, expected_path: str) -> dict[str, object]:
        url = initial_url
        for hop in range(4):
            if not _allowed_url(url, expected_path=expected_path):
                raise AdapterError(status_code=200)
            try:
                request = self._client.build_request(
                    "GET",
                    url,
                    headers={
                        "Accept": "application/json",
                        "Accept-Language": "zh-CN,zh;q=0.9",
                        "User-Agent": "gpu-radar/0.2",
                    },
                )
                # Strip any jar-attached cookies or auth per hop without mutating shared jar.
                request.headers.pop("cookie", None)
                request.headers.pop("authorization", None)
                response = await self._client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if hop == 3 or not location:
                            raise AdapterError(status_code=200)
                        url = urljoin(url, location)
                        continue
                    if response.status_code != 200:
                        raise AdapterError(
                            status_code=response.status_code,
                            retry_after_seconds=_parse_retry_after(
                                response.headers.get("Retry-After"), self._clock()
                            ),
                        )
                    content_len = response.headers.get("content-length", "").strip()
                    if (
                        content_len.isascii()
                        and content_len.isdigit()
                        and int(content_len) > MAX_JSON_BYTES
                    ):
                        raise AdapterError(status_code=200)
                    data = bytearray()
                    async for chunk in response.aiter_bytes(65536):
                        if (
                            len(data) + len(chunk) > MAX_JSON_BYTES
                            or response.num_bytes_downloaded > MAX_JSON_BYTES
                        ):
                            raise AdapterError(status_code=200)
                        data.extend(chunk)
                    text = data.decode("utf-8")
                    _check_json_depth(text)
                    parsed: object = json.loads(text, parse_float=Decimal)
                    doc = _as_dict(parsed)
                    if doc is None:
                        raise AdapterError(status_code=200)
                    return doc
                finally:
                    await response.aclose()
            except httpx.HTTPError:
                raise AdapterError(status_code=None) from None
            except (UnicodeError, ValueError, RecursionError, ArithmeticError):
                raise AdapterError(status_code=200) from None
        raise AdapterError(status_code=200)

    async def _resolve_datacenters(self) -> dict[int, str]:
        now = self._clock()
        if self._dc_cache is not None and now < self._dc_cache[1]:
            return self._dc_cache[0]
        payload = await self._get_json(self._datacenters_url, expected_path=_DATACENTERS_PATH)
        mapping = parse_gpuhome_datacenters(payload)
        self._dc_cache = (mapping, self._clock() + timedelta(seconds=self._dc_cache_ttl_seconds))
        return mapping

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch and parse one snapshot of GpuHome public GPU market offers."""
        if (
            query.product != GPUHOME_PRODUCT
            or query.credential_scope != "public"
            or query.page is not None
        ):
            raise AdapterError(status_code=None)

        datacenters = await self._resolve_datacenters()
        payload = await self._get_json(self._products_url, expected_path=_PRODUCTS_PATH)
        offers = parse_gpuhome_products(
            payload,
            datacenters=datacenters,
            fetched_at=self._clock(),
            ttl_seconds=self._ttl_seconds,
        )
        if query.region not in {"", "all"}:
            offers = tuple(item for item in offers if item.region == query.region)

        return OfferPage(offers=offers, next_page=None)

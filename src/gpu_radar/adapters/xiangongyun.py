"""Read-only adapter for Xiangongyun (仙宫云 xiangongyun.com) public GPU market API.

Verified against xiangongyun.com public read-only endpoint (no login required):
- POST https://api.xiangongyun.com/api/machine/list -> live GPU models, regions,
  deployability (`max > 0` and non-empty `data_center`, S2) and hourly CNY price
  scaled by `1e-8` yuan (`price_per_hour / 100_000_000`, P2).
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

XIANGONGYUN_PROVIDER: Final[str] = "xiangongyun"
XIANGONGYUN_PRODUCT: Final[str] = "xiangongyun_gpu"
XIANGONGYUN_ENDPOINT: Final[str] = "/api/machine/list"
XIANGONGYUN_LIST_URL: Final[str] = "https://api.xiangongyun.com/api/machine/list"
XIANGONGYUN_CONSOLE_URL: Final[str] = "https://www.xiangongyun.com/"
XIANGONGYUN_DEFAULT_TTL_SECONDS: Final[int] = 180
XIANGONGYUN_DISK_NOTE: Final[str] = "含默认系统盘/数据盘与基础网络，扩容盘与付费镜像另计"

MAX_JSON_BYTES: Final[int] = 4 * 1024 * 1024
MAX_MACHINES: Final[int] = 256
_PRICE_DIVISOR: Final[Decimal] = Decimal("100000000")

_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset(
    {"api.xiangongyun.com", "api.xiangongyun.com:443"}
)
_ALLOWED_PATHS: Final[frozenset[str]] = frozenset({"/api/machine/list"})
_INCLUDED_EXTRAS: Final[ExtraCosts] = ExtraCosts(
    included_items=frozenset({"disk_cost", "network_cost", "image_cost", "one_off_cost"})
)
_MODEL_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:NVIDIA\s+)?(?:GeForce\s+|Tesla\s+)?",
    re.IGNORECASE,
)
_RTX_D_RE: Final[re.Pattern[str]] = re.compile(r"\b(RTX\s+\d{4})\s+D\b", re.IGNORECASE)


def default_xiangongyun_query(region: str = "all") -> OfferQuery:
    """Build the canonical public query key for Xiangongyun GPU market listings."""
    return OfferQuery(
        product=XIANGONGYUN_PRODUCT,
        credential_scope="public",
        region=region,
        endpoint=XIANGONGYUN_ENDPOINT,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _allowed_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        url.isascii()
        and all(32 < ord(c) < 127 for c in url)
        and parts.scheme == "https"
        and parts.netloc.lower() in _ALLOWED_HOSTS
        and parts.path in _ALLOWED_PATHS
        and "?" not in url
        and "#" not in url
    )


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


def _as_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return None


def _as_exact_int(value: object) -> int | None:
    if type(value) is int:
        return value
    return None


def normalize_xiangongyun_gpu(raw_name: str) -> str:
    """Normalize Xiangongyun GPU names (e.g. 'RTX 4090 D' -> 'RTX 4090D')."""
    cleaned = " ".join(raw_name.strip().split())
    cleaned = _MODEL_PREFIX_RE.sub("", cleaned)
    cleaned = _RTX_D_RE.sub(r"\1D", cleaned)
    return " ".join(cleaned.split())


def _build_digest(
    *,
    dc_id: int | None,
    region: str,
    gpu_model_raw: str,
    vram_gb: int | None,
    cpu_core: int | None,
    memory_gb: int | None,
    disk_gb: int | None,
) -> str:
    encoded = json.dumps(
        {
            "dc_id": dc_id,
            "region": region,
            "gpu_model_raw": gpu_model_raw,
            "vram_gb": vram_gb,
            "cpu_core": cpu_core,
            "memory_gb": memory_gb,
            "disk_gb": disk_gb,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def parse_xiangongyun_machines(
    payload: dict[str, object],
    *,
    fetched_at: datetime,
    ttl_seconds: int = XIANGONGYUN_DEFAULT_TTL_SECONDS,
    status_code: int = 200,
) -> tuple[GPUOffer, ...]:
    """Parse `/api/machine/list` into verified `PUBLIC × S2 × P2` GPUOffer tuples."""
    if fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must have a timezone")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    if _as_exact_int(payload.get("code")) != 200:
        raise AdapterError(status_code=status_code)

    items = _as_list(payload.get("data"))
    if items is None or len(items) > MAX_MACHINES:
        raise AdapterError(status_code=status_code)

    expires_at = fetched_at + timedelta(seconds=ttl_seconds)
    offers: list[GPUOffer] = []

    for raw_item in items:
        item = _as_dict(raw_item)
        if item is None:
            raise AdapterError(status_code=status_code)

        name = _as_str(item.get("name")) or _as_str(item.get("gpu_model"))
        gpu_model_raw = _as_str(item.get("gpu_model")) or name
        if name is None or gpu_model_raw is None:
            raise AdapterError(status_code=status_code)

        gpu_model_norm = normalize_xiangongyun_gpu(name)
        if not gpu_model_norm:
            raise AdapterError(status_code=status_code)

        vram_raw = _as_exact_int(item.get("gpu_memory"))
        if vram_raw is not None and vram_raw < 0:
            raise AdapterError(status_code=status_code)
        vram_gb = vram_raw if vram_raw is not None and vram_raw > 0 else None

        price_raw = _as_exact_int(item.get("price_per_hour"))
        max_cards = _as_exact_int(item.get("max"))
        if price_raw is None or price_raw < 0 or max_cards is None or max_cards < 0:
            raise AdapterError(status_code=status_code)

        hourly: Decimal | None = None
        if price_raw > 0:
            hourly = Decimal(price_raw) / _PRICE_DIVISOR
            try:
                micro(hourly)
            except ValueError:
                raise AdapterError(status_code=status_code) from None

        cpu_core = _as_exact_int(item.get("cpu_core"))
        ram_raw = _as_exact_int(item.get("memory"))
        sys_disk = _as_exact_int(item.get("system_disk"))
        data_disk = _as_exact_int(item.get("data_disk"))
        for val in (cpu_core, ram_raw, sys_disk, data_disk):
            if val is not None and val < 0:
                raise AdapterError(status_code=status_code)

        cpu_str = f"{cpu_core}C" if cpu_core and cpu_core > 0 else None
        ram_gb = ram_raw if ram_raw and ram_raw > 0 else None
        total_disk = (sys_disk or 0) + (data_disk or 0)
        disk_gb = total_disk if total_disk > 0 else None

        raw_dcs = _as_list(item.get("data_center"))
        if raw_dcs is None:
            raise AdapterError(status_code=status_code)

        targets: list[tuple[int | None, str, bool]] = []
        if not raw_dcs:
            targets.append((None, "全部区域", False))
        else:
            for raw_dc in raw_dcs:
                dc = _as_dict(raw_dc)
                if dc is None:
                    raise AdapterError(status_code=status_code)
                dc_id = _as_exact_int(dc.get("id"))
                dc_name = _as_str(dc.get("name"))
                if dc_id is None or dc_name is None:
                    raise AdapterError(status_code=status_code)
                # Aligns with DeployV2 frontend: deployable iff price > 0, max > 0, and DC listed.
                targets.append((dc_id, dc_name, max_cards > 0 and hourly is not None))

        for dc_id, region, deployable in targets:
            availability = Availability.AVAILABLE if deployable else Availability.UNAVAILABLE
            digest = _build_digest(
                dc_id=dc_id,
                region=region,
                gpu_model_raw=gpu_model_raw,
                vram_gb=vram_gb,
                cpu_core=cpu_core,
                memory_gb=ram_gb,
                disk_gb=disk_gb,
            )
            try:
                offer = GPUOffer(
                    provider=XIANGONGYUN_PROVIDER,
                    product=XIANGONGYUN_PRODUCT,
                    account_id=None,
                    region=region,
                    zone=f"dc-{dc_id}" if dc_id is not None else None,
                    offer_id=f"xiangongyun:{digest}",
                    machine_id=None,
                    config_hash=f"xiangongyun-v1:{digest}",
                    access_mode=AccessMode.PUBLIC,
                    stock_level=StockLevel.S2,
                    price_level=PriceLevel.P2 if hourly is not None else PriceLevel.P1,
                    availability=availability,
                    available_count=None,
                    count_unit=None,
                    same_host=True,
                    gpu_model_norm=gpu_model_norm,
                    vram_gb=vram_gb,
                    gpu_count=1,
                    cpu=cpu_str,
                    ram_gb=ram_gb,
                    disk_gb=disk_gb,
                    currency="CNY",
                    billing_type="on_demand",
                    price_basis=PriceBasis.PER_GPU,
                    raw_price=hourly,
                    billing_granularity=1,
                    minimum_duration=0,
                    setup_time_estimate=0,
                    price_cny_per_gpu_hour=hourly,
                    total_cny_per_hour=hourly,
                    extra_costs=_INCLUDED_EXTRAS,
                    stock_expires_at=expires_at,
                    price_expires_at=expires_at,
                    fetched_at=fetched_at,
                    expires_at=expires_at,
                    disk_note=XIANGONGYUN_DISK_NOTE,
                    deep_link=XIANGONGYUN_CONSOLE_URL,
                )
            except Exception as exc:
                raise AdapterError(status_code=status_code) from exc
            offers.append(offer)

    return tuple(offers)


class XiangongyunAdapter(ReadOnlyAdapter):
    """Public, no-login read-only adapter for Xiangongyun (仙宫云) GPU listings."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        list_url: str = XIANGONGYUN_LIST_URL,
        ttl_seconds: int = XIANGONGYUN_DEFAULT_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._client = client
        self._list_url = list_url
        self._ttl_seconds = ttl_seconds
        self._clock = clock

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch live S2 availability + P2 hourly pricing from Xiangongyun."""
        if (
            query.product != XIANGONGYUN_PRODUCT
            or query.credential_scope != "public"
            or query.page is not None
        ):
            raise AdapterError(status_code=None)

        url = self._list_url
        for hop in range(4):
            if not _allowed_url(url):
                raise AdapterError(status_code=200)
            try:
                async with self._client.stream(
                    "POST",
                    url,
                    json={},
                    headers={
                        "Accept": "application/json",
                        "Accept-Language": "zh-CN,zh;q=0.9",
                        "User-Agent": "gpu-radar/0.2",
                    },
                    follow_redirects=False,
                ) as response:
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
                    data = bytearray()
                    async for chunk in response.aiter_bytes(65536):
                        if len(data) + len(chunk) > MAX_JSON_BYTES:
                            raise AdapterError(status_code=200)
                        data.extend(chunk)
                    parsed: object = json.loads(data.decode("utf-8"), parse_float=Decimal)
                    doc = _as_dict(parsed)
                    if doc is None:
                        raise AdapterError(status_code=200)
                    offers = parse_xiangongyun_machines(
                        doc,
                        fetched_at=self._clock(),
                        ttl_seconds=self._ttl_seconds,
                    )
                    break
            except httpx.HTTPError:
                raise AdapterError(status_code=None) from None
            except (UnicodeError, ValueError, RecursionError, ArithmeticError):
                raise AdapterError(status_code=200) from None
        else:
            raise AdapterError(status_code=200)

        if query.region not in {"", "all"}:
            offers = tuple(item for item in offers if item.region == query.region)

        return OfferPage(offers=offers, next_page=None)

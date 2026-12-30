"""Read-only public T1 adapter for SuanJiaYun (算家云 suanjiayun.com) GPU market.

Verified against live suanjiayun.com public read-only endpoints (no login required):
- GET https://suanjiayun.com/container/api/con_areas/list-nodes
  Discovers active domestic regions and GPU type IDs for Pro (versionType=0) and
  Air/Youth (versionType=1) pools; cached for 30 minutes.
- GET https://suanjiayun.com/container/api/con_nodes/realTime
  Returns per-physical-host real-time GPU inventory (`gpuSum - gpuUsed`, S3 same-host)
  and exact hourly CNY on-demand pricing (`amountPrice`, P2).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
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

SUANJIAYUN_PROVIDER: Final[str] = "suanjiayun"
SUANJIAYUN_PRODUCT: Final[str] = "suanjiayun_gpu"
SUANJIAYUN_ENDPOINT: Final[str] = "/container/api/con_nodes/realTime"
SUANJIAYUN_AREAS_ENDPOINT: Final[str] = "/container/api/con_areas/list-nodes"
SUANJIAYUN_AREAS_URL: Final[str] = "https://suanjiayun.com/container/api/con_areas/list-nodes"
SUANJIAYUN_REALTIME_URL: Final[str] = "https://suanjiayun.com/container/api/con_nodes/realTime"
SUANJIAYUN_CONSOLE_URL: Final[str] = "https://suanjiayun.com/container/"
SUANJIAYUN_DEFAULT_TTL_SECONDS: Final[int] = 180
SUANJIAYUN_CATALOG_CACHE_TTL_SECONDS: Final[int] = 1800
SUANJIAYUN_DISK_NOTE: Final[str] = "含默认系统盘与免费数据盘，扩容数据盘按天另计"

MAX_JSON_BYTES: Final[int] = 4 * 1024 * 1024
MAX_JSON_DEPTH: Final[int] = 32
MAX_LABEL_LEN: Final[int] = 128
MAX_AREAS: Final[int] = 128
MAX_GPU_TYPES: Final[int] = 256
MAX_NODES: Final[int] = 512
MAX_OFFERS: Final[int] = 2048
_DEFAULT_CARD_TIERS: Final[tuple[int, ...]] = (1, 2, 4, 8)
_DEFAULT_VERSION_TYPES: Final[tuple[int, ...]] = (0, 1)
_NVIDIA_GPU_TYPE_CODE: Final[int] = 2

_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "suanjiayun.com",
        "www.suanjiayun.com",
        "suanjiayun.com:443",
        "www.suanjiayun.com:443",
    }
)
_INCLUDED_EXTRAS: Final[ExtraCosts] = ExtraCosts(
    included_items=frozenset({"disk_cost", "network_cost", "image_cost", "one_off_cost"})
)
_MODEL_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:NVIDIA\s+)?(?:GeForce\s+|Tesla\s+)?",
    re.IGNORECASE,
)
_VRAM_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(TB|TiB|GB|GiB|G|MB|MiB|M)\s*$",
    re.IGNORECASE,
)
_NON_GPU_NAMES: Final[frozenset[str]] = frozenset({"cpu", "nogpu", "no gpu", "无gpu", "无卡"})


def default_suanjiayun_query(region: str = "all") -> OfferQuery:
    """Build the canonical public T1 query key for SuanJiaYun GPU market listings."""
    return OfferQuery(
        product=SUANJIAYUN_PRODUCT,
        credential_scope="public",
        region=region,
        endpoint=SUANJIAYUN_ENDPOINT,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _allowed_url(url: str, *, expected_path: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        url.isascii()
        and all(32 < ord(c) < 127 for c in url)
        and parts.scheme == "https"
        and parts.netloc.lower() in _ALLOWED_HOSTS
        and parts.path == expected_path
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


_HOURLY_PRICE_UNITS = frozenset({"小时", "hour", "元/小时", "元/卡时"})


def _parse_suanjiayun_hourly_price(
    row: dict[str, object], *, status_code: int
) -> tuple[Decimal | None, PriceLevel]:
    """Extract verified per-GPU hourly price.

    Distinguishes missing ``amountPrice`` from malformed values (raising ``AdapterError``),
    requires an explicit hourly unit on fallback ``price`` objects, and downgrades to ``P0``
    reference when unit evidence is missing or primary/fallback prices disagree.
    """
    has_primary = "amountPrice" in row and row["amountPrice"] is not None
    primary: Decimal | None = None
    if has_primary:
        primary = _as_exact_decimal(row["amountPrice"])
        if primary is None or primary < 0:
            raise AdapterError(status_code=status_code)

    raw_price_obj = row.get("price")
    fallback: Decimal | None = None
    if raw_price_obj is not None:
        price_obj = _as_dict(raw_price_obj)
        if price_obj is None:
            raise AdapterError(status_code=status_code)
        unit_raw = price_obj.get("unit")
        if unit_raw is not None and not isinstance(unit_raw, str):
            raise AdapterError(status_code=status_code)
        unit_str = _as_str(unit_raw)
        if unit_str is not None and unit_str.casefold() in _HOURLY_PRICE_UNITS:
            raw_val = price_obj.get("value")
            if raw_val is not None:
                parsed_val = _as_exact_decimal(raw_val)
                if parsed_val is None or parsed_val < 0:
                    raise AdapterError(status_code=status_code)
                fallback = parsed_val

    if primary is not None:
        if fallback is not None and fallback != primary:
            return None, PriceLevel.P0
        return primary, PriceLevel.P2

    if fallback is not None:
        return fallback, PriceLevel.P2

    # Missing amountPrice and fallback price lacks an explicit hourly unit -> reference only.
    if raw_price_obj is not None:
        return None, PriceLevel.P0

    raise AdapterError(status_code=status_code)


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


def _as_exact_int(value: object) -> int | None:
    if type(value) is int:
        return value
    return None


def _optional_exact_int(mapping: dict[str, object], key: str, *, status_code: int) -> int | None:
    if key not in mapping or mapping[key] is None:
        return None
    val = mapping[key]
    if type(val) is int:
        return val
    raise AdapterError(status_code=status_code)


def _as_exact_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > 32:
            return None
        try:
            parsed = Decimal(stripped)
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    return None


def _check_json_depth(text: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Reject deeply nested JSON before json.loads recursion."""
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


def _parse_vram_gb_floor(raw_value: str | None) -> int | None:
    """Conservative whole-GiB floor from labels such as '24GB' or '48 GB'."""
    if not raw_value:
        return None
    match = _VRAM_RE.match(raw_value)
    if not match:
        return None
    try:
        amount = Decimal(match.group(1))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    unit = match.group(2).lower()
    if unit in {"tb", "tib"}:
        gib = int(amount * Decimal(1024))
    elif unit in {"gb", "gib", "g"}:
        gib = int(amount)
    else:
        gib = int(amount // Decimal(1024))
    return gib if gib > 0 else None


def normalize_suanjiayun_gpu(raw_name: str) -> str:
    """Normalize SuanJiaYun GPU model labels while preserving meaningful variants."""
    cleaned = " ".join(raw_name.strip().split())
    cleaned = _MODEL_PREFIX_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def _is_non_gpu_node(raw_gpu_name: str, raw_vram_label: str | None) -> bool:
    if raw_gpu_name.strip().casefold() in _NON_GPU_NAMES:
        return True
    return raw_vram_label is not None and raw_vram_label.strip().casefold() in {"0", "0g", "0gb"}


def _extract_vram_label(gpu_type: dict[str, object]) -> str | None:
    params = _as_list(gpu_type.get("parameter"))
    if not params:
        return None
    for item in params:
        row = _as_dict(item)
        if row is None:
            continue
        key = _as_str(row.get("key"))
        name = _as_str(row.get("name"))
        if key == "xc" or name == "显存":
            return _as_str(row.get("value"))
    return None


def _build_digest(
    *,
    version_type: int,
    node_id: str,
    region_name: str,
    gpu_name: str,
    gpu_count: int,
    vram_gb: int | None,
    cpus_per_gpu: int | None,
    mem_per_gpu: int | None,
    disk_gb: int | None,
) -> str:
    payload = {
        "version_type": version_type,
        "node_id": node_id,
        "region_name": region_name,
        "gpu_name": gpu_name,
        "gpu_count": gpu_count,
        "vram_gb": vram_gb,
        "cpus_per_gpu": cpus_per_gpu,
        "mem_per_gpu": mem_per_gpu,
        "disk_gb": disk_gb,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def parse_suanjiayun_areas(
    payload: object,
    *,
    status_code: int = 200,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract unique `(area_ids, gpu_type_ids)` from `con_areas/list-nodes`."""
    raw_areas = _as_list(payload)
    if raw_areas is None or len(raw_areas) > MAX_AREAS:
        raise AdapterError(status_code=status_code)

    area_ids: list[str] = []
    seen_areas: set[str] = set()
    gpu_ids: list[str] = []
    seen_gpus: set[str] = set()

    for entry in raw_areas:
        row = _as_dict(entry)
        if row is None:
            raise AdapterError(status_code=status_code)
        area_id = _as_str(row.get("id"))
        if area_id is None or not area_id.isascii():
            raise AdapterError(status_code=status_code)
        if area_id not in seen_areas:
            seen_areas.add(area_id)
            area_ids.append(area_id)

        device_types = _as_list(row.get("con_deviceTypes"))
        if device_types is None:
            continue
        for dt in device_types:
            dt_row = _as_dict(dt)
            if dt_row is None:
                raise AdapterError(status_code=status_code)
            gpu_id = _as_str(dt_row.get("id"))
            if gpu_id is None or not gpu_id.isascii():
                raise AdapterError(status_code=status_code)
            if gpu_id not in seen_gpus:
                seen_gpus.add(gpu_id)
                gpu_ids.append(gpu_id)
                if len(gpu_ids) > MAX_GPU_TYPES:
                    raise AdapterError(status_code=status_code)

    return tuple(area_ids), tuple(gpu_ids)


def parse_suanjiayun_nodes(
    payload: object,
    *,
    version_type: int = 0,
    fetched_at: datetime,
    ttl_seconds: int = SUANJIAYUN_DEFAULT_TTL_SECONDS,
    card_tiers: Sequence[int] = _DEFAULT_CARD_TIERS,
    status_code: int = 200,
) -> tuple[GPUOffer, ...]:
    """Parse `con_nodes/realTime` JSON array into verified `PUBLIC × S3 × P2` offers."""
    if fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must have a timezone")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")

    raw_nodes = _as_list(payload)
    if raw_nodes is None or len(raw_nodes) > MAX_NODES:
        raise AdapterError(status_code=status_code)

    valid_tiers = tuple(sorted({t for t in card_tiers if type(t) is int and 1 <= t <= 1024}))
    if not valid_tiers or 1 not in valid_tiers:
        raise ValueError("card_tiers must include 1")

    expires_at = fetched_at + timedelta(seconds=ttl_seconds)
    offers: list[GPUOffer] = []

    for raw_node in raw_nodes:
        row = _as_dict(raw_node)
        if row is None:
            raise AdapterError(status_code=status_code)

        node_id = _as_str(row.get("nodeId"))
        area = _as_dict(row.get("area"))
        gpu_type = _as_dict(row.get("gpuType"))
        gpu_sum = _as_exact_int(row.get("gpuSum"))
        gpu_used = _as_exact_int(row.get("gpuUsed"))
        hourly_per_gpu, price_level = _parse_suanjiayun_hourly_price(row, status_code=status_code)

        if (
            node_id is None
            or not node_id.isascii()
            or area is None
            or gpu_type is None
            or gpu_sum is None
            or gpu_sum < 0
            or gpu_used is None
            or gpu_used < 0
        ):
            raise AdapterError(status_code=status_code)

        region_name = _as_str(area.get("name"))
        gpu_name_raw = _as_str(gpu_type.get("name"))
        if region_name is None or gpu_name_raw is None:
            raise AdapterError(status_code=status_code)

        vram_label = _extract_vram_label(gpu_type)
        if _is_non_gpu_node(gpu_name_raw, vram_label):
            continue

        gpu_model_norm = normalize_suanjiayun_gpu(gpu_name_raw)
        if not gpu_model_norm:
            raise AdapterError(status_code=status_code)

        if hourly_per_gpu is not None:
            try:
                micro(hourly_per_gpu)
            except ValueError:
                raise AdapterError(status_code=status_code) from None

        container_type = (_as_str(row.get("containerType")) or "").casefold()
        is_offline = container_type == "offline"
        idle_gpus = 0 if is_offline else max(0, gpu_sum - gpu_used)

        cpus_per_gpu = _optional_exact_int(row, "cpusEachGPU", status_code=status_code)
        mem_per_gpu = _optional_exact_int(row, "memoryEachGPU", status_code=status_code)
        data_disk = _optional_exact_int(row, "dataDisk", status_code=status_code)
        system_disk = _optional_exact_int(row, "systemDisk", status_code=status_code)
        if (
            (cpus_per_gpu is not None and cpus_per_gpu < 0)
            or (mem_per_gpu is not None and mem_per_gpu < 0)
            or (data_disk is not None and data_disk < 0)
            or (system_disk is not None and system_disk < 0)
        ):
            raise AdapterError(status_code=status_code)

        vram_gb = _parse_vram_gb_floor(vram_label)
        disk_gb = (
            data_disk
            if data_disk and data_disk > 0
            else (system_disk if system_disk and system_disk > 0 else None)
        )
        zone = _as_str(row.get("name"))
        raw_driver = _as_str(row.get("driver"))
        driver = None if raw_driver in {None, "-", "--"} else raw_driver
        node_vt = _optional_exact_int(row, "versionType", status_code=status_code)
        effective_vt = version_type if node_vt is None else node_vt

        counts_to_emit = (
            tuple(t for t in valid_tiers if t <= idle_gpus)
            if idle_gpus > 0 and price_level == PriceLevel.P2
            else (1,)
        )
        if len(offers) + len(counts_to_emit) > MAX_OFFERS:
            raise AdapterError(status_code=status_code)

        for gpu_count in counts_to_emit:
            total_hourly: Decimal | None = None
            if hourly_per_gpu is not None:
                total_hourly = hourly_per_gpu * Decimal(gpu_count)
                try:
                    micro(total_hourly)
                except ValueError:
                    raise AdapterError(status_code=status_code) from None

            availability = (
                Availability.AVAILABLE if idle_gpus >= gpu_count else Availability.UNAVAILABLE
            )
            avail_count = idle_gpus if availability == Availability.AVAILABLE else 0
            total_cpu = (
                f"{cpus_per_gpu * gpu_count}C" if cpus_per_gpu and cpus_per_gpu > 0 else None
            )
            total_ram = mem_per_gpu * gpu_count if mem_per_gpu and mem_per_gpu > 0 else None
            digest = _build_digest(
                version_type=effective_vt,
                node_id=node_id,
                region_name=region_name,
                gpu_name=gpu_name_raw,
                gpu_count=gpu_count,
                vram_gb=vram_gb,
                cpus_per_gpu=cpus_per_gpu,
                mem_per_gpu=mem_per_gpu,
                disk_gb=disk_gb,
            )

            try:
                offer = GPUOffer(
                    provider=SUANJIAYUN_PROVIDER,
                    product=SUANJIAYUN_PRODUCT,
                    account_id="public",
                    region=region_name,
                    zone=zone,
                    offer_id=f"suanjiayun:{effective_vt}:{node_id}:{gpu_count}",
                    machine_id=node_id,
                    config_hash=f"suanjiayun-v1:{digest}",
                    access_mode=AccessMode.PUBLIC,
                    stock_level=StockLevel.S3,
                    price_level=price_level,
                    availability=availability,
                    available_count=avail_count,
                    count_unit="gpu",
                    same_host=True,
                    gpu_model_norm=gpu_model_norm,
                    vram_gb=vram_gb,
                    gpu_count=gpu_count,
                    cpu=total_cpu,
                    ram_gb=total_ram,
                    driver=driver,
                    disk_gb=disk_gb,
                    currency="CNY",
                    billing_type="on_demand",
                    price_basis=PriceBasis.PER_GPU,
                    raw_price=hourly_per_gpu,
                    billing_granularity=1,
                    minimum_duration=0,
                    setup_time_estimate=0,
                    price_cny_per_gpu_hour=hourly_per_gpu,
                    total_cny_per_hour=total_hourly,
                    extra_costs=_INCLUDED_EXTRAS,
                    stock_expires_at=expires_at,
                    price_expires_at=expires_at,
                    fetched_at=fetched_at,
                    expires_at=expires_at,
                    disk_note=SUANJIAYUN_DISK_NOTE,
                    deep_link=SUANJIAYUN_CONSOLE_URL,
                )
            except Exception as exc:
                raise AdapterError(status_code=status_code) from exc
            offers.append(offer)

    return tuple(offers)


class SuanjiayunAdapter(ReadOnlyAdapter):
    """Public read-only T1 adapter for SuanJiaYun real-time container GPU nodes."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        areas_url: str = SUANJIAYUN_AREAS_URL,
        realtime_url: str = SUANJIAYUN_REALTIME_URL,
        version_types: Sequence[int] = _DEFAULT_VERSION_TYPES,
        catalog_cache_ttl_seconds: int = SUANJIAYUN_CATALOG_CACHE_TTL_SECONDS,
        ttl_seconds: int = SUANJIAYUN_DEFAULT_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        clean_vts = tuple(dict.fromkeys(v for v in version_types if type(v) is int and v >= 0))
        if not clean_vts or ttl_seconds <= 0 or catalog_cache_ttl_seconds <= 0:
            raise ValueError("Invalid SuanJiaYun adapter configuration")
        self._client = client
        self._areas_url = areas_url
        self._realtime_url = realtime_url
        self._version_types = clean_vts
        self._catalog_cache_ttl_seconds = catalog_cache_ttl_seconds
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._catalog_cache: dict[int, tuple[tuple[str, ...], tuple[str, ...], datetime]] = {}

    async def _get_json(
        self,
        initial_url: str,
        *,
        expected_path: str,
        params: dict[str, str | int],
    ) -> object:
        url = initial_url
        current_params: dict[str, str | int] | None = params
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": SUANJIAYUN_CONSOLE_URL,
            "User-Agent": "gpu-radar/0.2",
        }

        for hop in range(4):
            if not _allowed_url(url, expected_path=expected_path):
                raise AdapterError(status_code=200)
            try:
                request = self._client.build_request(
                    "GET", url, params=current_params, headers=headers
                )
                for auth_hdr in ("cookie", "authorization", "x-token", "x-auth-token", "token"):
                    request.headers.pop(auth_hdr, None)
                response = await self._client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if hop == 3 or not location:
                            raise AdapterError(status_code=200)
                        url = urljoin(url, location)
                        current_params = None
                        continue
                    if response.status_code == 429:
                        raise AdapterError(
                            status_code=429,
                            retry_after_seconds=_parse_retry_after(
                                response.headers.get("Retry-After"), self._clock()
                            ),
                        )
                    if response.status_code != 200:
                        raise AdapterError(status_code=response.status_code)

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
                    return parsed
                finally:
                    await response.aclose()
            except AdapterError:
                raise
            except httpx.HTTPError:
                raise AdapterError(status_code=None) from None
            except (UnicodeError, ValueError, RecursionError, ArithmeticError):
                raise AdapterError(status_code=200) from None
        raise AdapterError(status_code=200)

    async def _resolve_catalog(self, version_type: int) -> tuple[tuple[str, ...], tuple[str, ...]]:
        now = self._clock()
        cached = self._catalog_cache.get(version_type)
        if cached is not None and now < cached[2]:
            return cached[0], cached[1]

        payload = await self._get_json(
            self._areas_url,
            expected_path=SUANJIAYUN_AREAS_ENDPOINT,
            params={
                "globalOp": "neq",
                "versionType": version_type,
                "gpuType": _NVIDIA_GPU_TYPE_CODE,
            },
        )
        area_ids, gpu_ids = parse_suanjiayun_areas(payload)
        expires_at = self._clock() + timedelta(seconds=self._catalog_cache_ttl_seconds)
        self._catalog_cache[version_type] = (area_ids, gpu_ids, expires_at)
        return area_ids, gpu_ids

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch live public GPU host offers across configured SuanJiaYun pools."""
        if query.product != SUANJIAYUN_PRODUCT or query.credential_scope != "public":
            raise AdapterError(status_code=None)
        if query.page is not None:
            raise AdapterError(status_code=200)

        all_offers: list[GPUOffer] = []
        for version_type in self._version_types:
            area_ids, gpu_ids = await self._resolve_catalog(version_type)
            if not area_ids or not gpu_ids:
                continue
            where_filter = {
                "where": {
                    "areas": list(area_ids),
                    "gpuTypes": list(gpu_ids),
                    "chargeMode": "amount",
                    "count": 1,
                    "versionType": version_type,
                    "global": {"neq": 1},
                    "or": [{"shareResource": 1}],
                }
            }
            payload = await self._get_json(
                self._realtime_url,
                expected_path=SUANJIAYUN_ENDPOINT,
                params={"filter": json.dumps(where_filter, separators=(",", ":"))},
            )
            pool_offers = parse_suanjiayun_nodes(
                payload,
                version_type=version_type,
                fetched_at=self._clock(),
                ttl_seconds=self._ttl_seconds,
            )
            all_offers.extend(pool_offers)
            if len(all_offers) > MAX_OFFERS:
                raise AdapterError(status_code=200)

        offers = tuple(all_offers)
        if query.region not in {"", "all"}:
            offers = tuple(item for item in offers if item.region == query.region)
        return OfferPage(offers=offers, next_page=None)

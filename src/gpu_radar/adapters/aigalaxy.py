"""Read-only adapter for AI Galaxy (智星云 gpu.ai-galaxy.com) public GPU store API.

Verified against gpu.ai-galaxy.com public read-only endpoints (no login required):
- POST https://gpu.ai-galaxy.com/api/store/get_store_selector_options -> district label map
- POST https://gpu.ai-galaxy.com/api/store/get_kvm_gpu_selector -> live ValidCards counts (S3)
- POST https://gpu.ai-galaxy.com/api/gpu_priceinfo -> exact per-GPU hourly CNY price (P2)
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

AIGALAXY_PROVIDER: Final[str] = "aigalaxy"
AIGALAXY_PRODUCT: Final[str] = "aigalaxy_gpu"
AIGALAXY_ENDPOINT: Final[str] = "/api/store/get_kvm_gpu_selector"
AIGALAXY_SELECTOR_URL: Final[str] = "https://gpu.ai-galaxy.com/api/store/get_kvm_gpu_selector"
AIGALAXY_OPTIONS_URL: Final[str] = "https://gpu.ai-galaxy.com/api/store/get_store_selector_options"
AIGALAXY_PRICEINFO_URL: Final[str] = "https://gpu.ai-galaxy.com/api/gpu_priceinfo"
AIGALAXY_CONSOLE_URL: Final[str] = "https://gpu.ai-galaxy.com/store"
AIGALAXY_DEFAULT_TTL_SECONDS: Final[int] = 180
AIGALAXY_OPTIONS_CACHE_TTL_SECONDS: Final[int] = 1800
AIGALAXY_DISK_NOTE: Final[str] = "含基础系统盘与32M带宽，新增数据盘与超额带宽另计"

MAX_JSON_BYTES: Final[int] = 4 * 1024 * 1024
MAX_JSON_DEPTH: Final[int] = 32
MAX_LABEL_LEN: Final[int] = 128
MAX_GPU_COUNT: Final[int] = 1024
MAX_DISTRICTS: Final[int] = 256
MAX_GPU_TYPES: Final[int] = 256
MAX_CARD_TIERS_PER_GPU: Final[int] = 32
MAX_OFFERS: Final[int] = 2048
_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset(
    {"gpu.ai-galaxy.com", "gpu.ai-galaxy.com:443", "gpu.ai-galaxy.cn", "gpu.ai-galaxy.cn:443"}
)
_ALLOWED_PATHS: Final[frozenset[str]] = frozenset(
    {
        "/api/store/get_kvm_gpu_selector",
        "/api/store/get_store_selector_options",
        "/api/gpu_priceinfo",
    }
)
_INCLUDED_EXTRAS: Final[ExtraCosts] = ExtraCosts(
    included_items=frozenset({"disk_cost", "network_cost", "image_cost", "one_off_cost"})
)
_MODEL_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:NVIDIA\s+)?(?:GeForce\s+|Tesla\s+)?",
    re.IGNORECASE,
)


def default_aigalaxy_query(region: str = "all") -> OfferQuery:
    """Build the canonical public query key for AI Galaxy KVM GPU store."""
    return OfferQuery(
        product=AIGALAXY_PRODUCT,
        credential_scope="public",
        region=region,
        endpoint=AIGALAXY_ENDPOINT,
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


def _as_decimal(value: object) -> Decimal | None:
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = Decimal(stripped)
        except Exception:
            return None
        return parsed if parsed.is_finite() else None
    return None


def normalize_aigalaxy_gpu(raw_name: str) -> str:
    """Normalize AI Galaxy GPU labels while keeping meaningful model variants."""
    cleaned = " ".join(raw_name.strip().split())
    cleaned = _MODEL_PREFIX_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def parse_aigalaxy_districts(
    payload: dict[str, object], *, status_code: int = 200
) -> dict[str, str]:
    """Parse `/api/store/get_store_selector_options` district value -> label map."""
    if _as_exact_int(payload.get("status")) != 0:
        raise AdapterError(status_code=status_code)
    data = _as_dict(payload.get("data"))
    if data is None:
        raise AdapterError(status_code=status_code)
    items = _as_list(data.get("district_selector"))
    if items is None or len(items) > MAX_DISTRICTS:
        raise AdapterError(status_code=status_code)
    mapping: dict[str, str] = {}
    for entry in items:
        row = _as_dict(entry)
        if row is None:
            raise AdapterError(status_code=status_code)
        val = _as_str(row.get("value"))
        label = _as_str(row.get("label"))
        if val is None or label is None:
            raise AdapterError(status_code=status_code)
        mapping[val] = label
    return mapping


def _build_digest(*, raw_gpu: str, gpu_count: int, vram_gb: int | None) -> str:
    """Stable per-configuration history key (excludes fluctuating ValidDistricts set)."""
    encoded = json.dumps(
        {"gpu": raw_gpu, "gpu_count": gpu_count, "vram_gb": vram_gb},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def parse_aigalaxy_offers(
    selector_payload: dict[str, object],
    priceinfo_payload: dict[str, object],
    *,
    districts: dict[str, str],
    fetched_at: datetime,
    stock_fetched_at: datetime | None = None,
    price_fetched_at: datetime | None = None,
    ttl_seconds: int = AIGALAXY_DEFAULT_TTL_SECONDS,
    stock_ttl_seconds: int | None = None,
    price_ttl_seconds: int | None = None,
    deep_link: str | None = None,
    status_code: int = 200,
) -> tuple[GPUOffer, ...]:
    """Parse AI Galaxy selector + priceinfo responses into `PUBLIC × S3 × P2` offers."""
    effective_stock_at = fetched_at if stock_fetched_at is None else stock_fetched_at
    effective_price_at = fetched_at if price_fetched_at is None else price_fetched_at
    if (
        fetched_at.utcoffset() is None
        or effective_stock_at.utcoffset() is None
        or effective_price_at.utcoffset() is None
    ):
        raise ValueError("fetched_at, stock_fetched_at, and price_fetched_at must have a timezone")
    effective_stock_ttl = ttl_seconds if stock_ttl_seconds is None else stock_ttl_seconds
    effective_price_ttl = ttl_seconds if price_ttl_seconds is None else price_ttl_seconds
    if ttl_seconds <= 0 or effective_stock_ttl <= 0 or effective_price_ttl <= 0:
        raise ValueError("ttl_seconds must be positive")
    if (
        _as_exact_int(selector_payload.get("status")) != 0
        or _as_exact_int(priceinfo_payload.get("status")) != 0
    ):
        raise AdapterError(status_code=status_code)

    sel_data = _as_dict(selector_payload.get("data"))
    price_data = _as_dict(priceinfo_payload.get("data"))
    if sel_data is None or price_data is None:
        raise AdapterError(status_code=status_code)

    all_gputypes = _as_list(sel_data.get("all_gputypes"))
    resource_map = _as_dict(sel_data.get("gpu_resource_map"))
    configs_map = _as_dict(price_data.get("gpuConfigsMap"))
    fallback_price_map = _as_dict(price_data.get("price")) or {}
    fallback_mem_map = _as_dict(price_data.get("gpuMemMap")) or {}

    if (
        all_gputypes is None
        or resource_map is None
        or configs_map is None
        or len(all_gputypes) > MAX_GPU_TYPES
    ):
        raise AdapterError(status_code=status_code)

    stock_expires_at = effective_stock_at + timedelta(seconds=effective_stock_ttl)
    price_expires_at = effective_price_at + timedelta(seconds=effective_price_ttl)
    expires_at = min(stock_expires_at, price_expires_at)
    offer_fetched_at = min(fetched_at, effective_stock_at, effective_price_at)
    offers: list[GPUOffer] = []

    for raw_gpu_obj in all_gputypes:
        raw_gpu = _as_str(raw_gpu_obj)
        if raw_gpu is None:
            raise AdapterError(status_code=status_code)
        if raw_gpu.casefold() == "cpu":
            continue

        res_entry = _as_dict(resource_map.get(raw_gpu))
        if res_entry is None:
            raise AdapterError(status_code=status_code)

        valid_cards_raw = _as_dict(res_entry.get("ValidCards"))
        if valid_cards_raw is None or len(valid_cards_raw) > MAX_CARD_TIERS_PER_GPU:
            raise AdapterError(status_code=status_code)

        card_counts: dict[int, int] = {}
        for k, v in valid_cards_raw.items():
            if not k.isascii() or not k.isdigit():
                raise AdapterError(status_code=status_code)
            gpu_num = int(k)
            cnt = _as_exact_int(v)
            if gpu_num <= 0 or gpu_num > MAX_GPU_COUNT or cnt is None or cnt < 0:
                raise AdapterError(status_code=status_code)
            card_counts[gpu_num] = cnt

        raw_valid_districts_obj = res_entry.get("ValidDistricts")
        if raw_valid_districts_obj is None:
            valid_dist_codes: list[str] = []
        else:
            raw_valid_districts = _as_list(raw_valid_districts_obj)
            if raw_valid_districts is None or len(raw_valid_districts) > MAX_DISTRICTS:
                raise AdapterError(status_code=status_code)
            valid_dist_codes = [
                d for d in (_as_str(x) for x in raw_valid_districts) if d is not None
            ]

        raw_valid_hosts_obj = res_entry.get("ValidHosts")
        valid_hosts_explicit_empty = False
        if raw_valid_hosts_obj is not None:
            raw_valid_hosts = _as_list(raw_valid_hosts_obj)
            if raw_valid_hosts is None:
                raise AdapterError(status_code=status_code)
            valid_hosts_explicit_empty = len(raw_valid_hosts) == 0

        has_confirmed_district = len(valid_dist_codes) > 0
        district_key = ",".join(sorted(set(valid_dist_codes))) if has_confirmed_district else None
        region_names = [districts.get(code, code) for code in valid_dist_codes]
        region = "/".join(dict.fromkeys(region_names)) if region_names else "区域未确认"

        cfg = _as_dict(configs_map.get(raw_gpu))
        hourly_raw = (
            _as_decimal(cfg.get("KvmPriceHour"))
            if cfg is not None and cfg.get("KvmPriceHour") is not None
            else _as_decimal(fallback_price_map.get(raw_gpu))
        )
        if hourly_raw is None or hourly_raw < 0:
            raise AdapterError(status_code=status_code)
        try:
            micro(hourly_raw)
        except ValueError:
            raise AdapterError(status_code=status_code) from None

        vram_raw = (
            _as_exact_int(cfg.get("GpuMemory"))
            if cfg is not None and cfg.get("GpuMemory") is not None
            else _as_exact_int(fallback_mem_map.get(raw_gpu))
        )
        vram_gb = vram_raw if vram_raw is not None and vram_raw > 0 else None

        gpu_model_norm = normalize_aigalaxy_gpu(raw_gpu)
        if not gpu_model_norm:
            raise AdapterError(status_code=status_code)

        # Keep every explicitly listed card tier (including explicit 0 for out-of-stock history),
        # plus 1-GPU baseline (marked UNKNOWN if "1" key is absent rather than fabricated as 0).
        counts_to_emit = sorted({1, *card_counts.keys()})
        if len(offers) + len(counts_to_emit) > MAX_OFFERS:
            raise AdapterError(status_code=status_code)
        for gpu_count in counts_to_emit:
            total_hourly = hourly_raw * Decimal(gpu_count)
            try:
                micro(total_hourly)
            except ValueError:
                raise AdapterError(status_code=status_code) from None

            if gpu_count not in card_counts:
                stock_level = StockLevel.S1
                availability = Availability.UNKNOWN
                avail_count: int | None = None
                count_unit = None
                same_host: bool | None = None if gpu_count > 1 else True
                offer_region = region
                offer_zone = district_key
            else:
                raw_cnt = card_counts[gpu_count]
                if raw_cnt == 0:
                    stock_level = StockLevel.S3
                    availability = Availability.UNAVAILABLE
                    avail_count = 0
                    count_unit = "configuration"
                    same_host = True
                    offer_region = region if has_confirmed_district else "全网无可用区"
                    offer_zone = district_key
                elif not has_confirmed_district:
                    # Positive ValidCards without any ValidDistricts: never borrow all_districts
                    # to assert live regional stock or multi-GPU same-host placement.
                    stock_level = StockLevel.S1
                    availability = Availability.UNKNOWN
                    avail_count = None
                    count_unit = None
                    same_host = None if gpu_count > 1 else True
                    offer_region = "区域未确认"
                    offer_zone = None
                else:
                    stock_level = StockLevel.S3
                    availability = Availability.AVAILABLE
                    avail_count = raw_cnt
                    count_unit = "configuration"
                    # Explicit empty ValidHosts contradicts multi-GPU same-host confirmation.
                    same_host = None if (gpu_count > 1 and valid_hosts_explicit_empty) else True
                    offer_region = region
                    offer_zone = district_key

            digest = _build_digest(
                raw_gpu=raw_gpu,
                gpu_count=gpu_count,
                vram_gb=vram_gb,
            )
            try:
                offer = GPUOffer(
                    provider=AIGALAXY_PROVIDER,
                    product=AIGALAXY_PRODUCT,
                    account_id=None,
                    region=offer_region,
                    zone=offer_zone,
                    offer_id=f"aigalaxy:{digest}",
                    machine_id=None,
                    config_hash=f"aigalaxy-kvm-v2:{digest}",
                    access_mode=AccessMode.PUBLIC,
                    stock_level=stock_level,
                    price_level=PriceLevel.P2,
                    availability=availability,
                    available_count=avail_count,
                    count_unit=count_unit,
                    same_host=same_host,
                    gpu_model_norm=gpu_model_norm,
                    vram_gb=vram_gb,
                    gpu_count=gpu_count,
                    currency="CNY",
                    billing_type="on_demand",
                    price_basis=PriceBasis.PER_GPU,
                    raw_price=hourly_raw,
                    billing_granularity=1,
                    minimum_duration=0,
                    setup_time_estimate=0,
                    price_cny_per_gpu_hour=hourly_raw,
                    total_cny_per_hour=total_hourly,
                    extra_costs=_INCLUDED_EXTRAS,
                    stock_expires_at=stock_expires_at,
                    price_expires_at=price_expires_at,
                    fetched_at=offer_fetched_at,
                    expires_at=expires_at,
                    disk_note=AIGALAXY_DISK_NOTE,
                    deep_link=deep_link,
                )
            except Exception as exc:
                raise AdapterError(status_code=status_code) from exc
            offers.append(offer)

    return tuple(offers)


class AigalaxyAdapter(ReadOnlyAdapter):
    """Public, no-login read-only adapter for AI Galaxy (智星云) KVM GPU store."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        selector_url: str = AIGALAXY_SELECTOR_URL,
        options_url: str = AIGALAXY_OPTIONS_URL,
        priceinfo_url: str = AIGALAXY_PRICEINFO_URL,
        deep_link: str | None = None,
        ttl_seconds: int = AIGALAXY_DEFAULT_TTL_SECONDS,
        stock_ttl_seconds: int | None = None,
        price_ttl_seconds: int | None = None,
        options_cache_ttl_seconds: int = AIGALAXY_OPTIONS_CACHE_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        eff_stock_ttl = ttl_seconds if stock_ttl_seconds is None else stock_ttl_seconds
        eff_price_ttl = ttl_seconds if price_ttl_seconds is None else price_ttl_seconds
        if (
            ttl_seconds <= 0
            or eff_stock_ttl <= 0
            or eff_price_ttl <= 0
            or options_cache_ttl_seconds <= 0
        ):
            raise ValueError("TTL values must be positive")
        self._client = client
        self._selector_url = selector_url
        self._options_url = options_url
        self._priceinfo_url = priceinfo_url
        self._deep_link = deep_link
        self._ttl_seconds = ttl_seconds
        self._stock_ttl_seconds = eff_stock_ttl
        self._price_ttl_seconds = eff_price_ttl
        self._options_cache_ttl_seconds = options_cache_ttl_seconds
        self._clock = clock
        self._districts_cache: tuple[dict[str, str], datetime] | None = None

    async def _post_json(self, initial_url: str) -> dict[str, object]:
        url = initial_url
        for hop in range(4):
            if not _allowed_url(url):
                raise AdapterError(status_code=200)
            try:
                request = self._client.build_request(
                    "POST",
                    url,
                    data={},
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

    async def _resolve_districts(self) -> dict[str, str]:
        now = self._clock()
        if self._districts_cache is not None and now < self._districts_cache[1]:
            return self._districts_cache[0]
        payload = await self._post_json(self._options_url)
        mapping = parse_aigalaxy_districts(payload)
        self._districts_cache = (
            mapping,
            self._clock() + timedelta(seconds=self._options_cache_ttl_seconds),
        )
        return mapping

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch live S3 ValidCards availability + P2 KVM hourly pricing from AI Galaxy."""
        if (
            query.product != AIGALAXY_PRODUCT
            or query.credential_scope != "public"
            or query.page is not None
        ):
            raise AdapterError(status_code=None)

        districts = await self._resolve_districts()
        selector_payload = await self._post_json(self._selector_url)
        stock_fetched_at = self._clock()
        priceinfo_payload = await self._post_json(self._priceinfo_url)
        price_fetched_at = self._clock()
        offers = parse_aigalaxy_offers(
            selector_payload,
            priceinfo_payload,
            districts=districts,
            fetched_at=min(stock_fetched_at, price_fetched_at),
            stock_fetched_at=stock_fetched_at,
            price_fetched_at=price_fetched_at,
            ttl_seconds=self._ttl_seconds,
            stock_ttl_seconds=self._stock_ttl_seconds,
            price_ttl_seconds=self._price_ttl_seconds,
            deep_link=self._deep_link,
        )
        if query.region not in {"", "all"}:
            offers = tuple(item for item in offers if item.region == query.region)

        return OfferPage(offers=offers, next_page=None)

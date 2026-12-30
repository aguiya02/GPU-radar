"""Read-only T2 browser-relay adapter for AutoDL (autodl.com) container GPU market.

Verified against live AutoDL web console read-only endpoints (session via local relay):
- GET  https://www.autodl.com/api/v1/region/list
  Public metadata, 30-min cache, filters `visible == "all"`.
- POST https://www.autodl.com/api/v1/user/machine/list
  Headers: Authorization / Cookie (from local keyring RelayCredentials), appversion
  Response: {"code": "Success", "data": {"list": [...]}}
  Pricing: `payg_price` in milliyuan (1/1000 CNY per GPU-hour, exact Decimal).
  Stock: `gpu_idle_num` per physical host (`machine_id`), verified S3 same-host counts.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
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
from gpu_radar.core.relay import (
    DEFAULT_ALIAS,
    RelayCredentials,
    SecretStoreUnavailable,
    validate_relay_alias,
)

AUTODL_PROVIDER: Final[str] = "autodl"
AUTODL_PRODUCT: Final[str] = "autodl"
AUTODL_ENDPOINT: Final[str] = "/api/v1/user/machine/list"
AUTODL_REGION_LIST_ENDPOINT: Final[str] = "/api/v1/region/list"
AUTODL_MACHINE_LIST_URL: Final[str] = "https://www.autodl.com/api/v1/user/machine/list"
AUTODL_REGION_LIST_URL: Final[str] = "https://www.autodl.com/api/v1/region/list"
AUTODL_MARKET_URL: Final[str] = "https://www.autodl.com/market/list"
AUTODL_ORIGIN: Final[str] = "https://www.autodl.com"
AUTODL_DEFAULT_APP_VERSION: Final[str] = "v6.62.0-6-ge6714802"
AUTODL_DEFAULT_TTL_SECONDS: Final[int] = 180
AUTODL_REGION_CACHE_TTL_SECONDS: Final[int] = 1800
AUTODL_DISK_NOTE: Final[str] = "含默认系统盘与免费数据盘，扩容数据盘与超额流量按平台规则另计"

MAX_JSON_BYTES: Final[int] = 4 * 1024 * 1024
MAX_JSON_DEPTH: Final[int] = 32
MAX_LABEL_LEN: Final[int] = 128
MAX_REGIONS: Final[int] = 256
MAX_MACHINES_PER_PAGE: Final[int] = 200
MAX_OFFERS_PER_PAGE: Final[int] = 1024
DEFAULT_PAGE_SIZE: Final[int] = 90
DEFAULT_MAX_PAGES: Final[int] = 2
_GIB: Final[int] = 1024 * 1024 * 1024
_MILLIYUAN_DIVISOR: Final[Decimal] = Decimal(1000)
_DEFAULT_CARD_TIERS: Final[tuple[int, ...]] = (1, 2, 4, 8)

_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset(
    {"www.autodl.com", "autodl.com", "www.autodl.com:443", "autodl.com:443"}
)
_INCLUDED_EXTRAS: Final[ExtraCosts] = ExtraCosts(
    included_items=frozenset({"disk_cost", "network_cost", "image_cost", "one_off_cost"})
)
_MODEL_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:NVIDIA\s+)?(?:GeForce\s+|Tesla\s+)?",
    re.IGNORECASE,
)
_CAPTCHA_HINTS: Final[tuple[str, ...]] = (
    "captcha",
    "verify",
    "slider",
    "risk",
    "challenge",
    "滑块",
    "验证",
    "风控",
)
_AUTH_HINTS: Final[tuple[str, ...]] = (
    "unauth",
    "login",
    "token",
    "session",
    "expired",
    "forbidden",
    "登录",
    "未认证",
    "鉴权",
)
_RATE_LIMIT_HINTS: Final[tuple[str, ...]] = (
    "rate",
    "too many",
    "limit",
    "frequent",
    "频繁",
    "限流",
)

type CredentialsGetter = Callable[[str], RelayCredentials | None]


def default_autodl_query(
    region: str = "all",
    *,
    account_id: str = DEFAULT_ALIAS,
) -> OfferQuery:
    """Build the canonical T2 relay query key for AutoDL (product matches RELAY_PROVIDERS)."""
    cleaned = validate_relay_alias(account_id.strip())
    return OfferQuery(
        product=AUTODL_PRODUCT,
        credential_scope=cleaned,
        region=region,
        endpoint=AUTODL_ENDPOINT,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _allowed_url(url: str, *, expected_path: str = AUTODL_ENDPOINT) -> bool:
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


def _optional_bool(
    mapping: dict[str, object], key: str, *, default: bool, status_code: int
) -> bool:
    if key not in mapping or mapping[key] is None:
        return default
    val = mapping[key]
    if type(val) is bool:
        return val
    raise AdapterError(status_code=status_code)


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


def _bytes_to_gb_floor(raw_bytes: int | None) -> int | None:
    """Conservative whole GiB floor; < 1 GiB returns None to protect min_vram_gb checks."""
    if raw_bytes is None or raw_bytes <= 0:
        return None
    gib = raw_bytes // _GIB
    return gib if gib > 0 else None


def normalize_autodl_gpu(raw_name: str) -> str:
    """Normalize AutoDL GPU labels while preserving meaningful variants (4090D, SXM4, etc.)."""
    cleaned = " ".join(raw_name.strip().split())
    cleaned = _MODEL_PREFIX_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def _build_digest(
    *,
    machine_id: str,
    region_name: str,
    gpu_name: str,
    gpu_count: int,
    gpu_memory: int,
    cpu_per_gpu: int | None,
    mem_per_gpu: int | None,
    max_instance_disk_size: int | None,
) -> str:
    payload = {
        "machine_id": machine_id,
        "region_name": region_name,
        "gpu_name": gpu_name,
        "gpu_count": gpu_count,
        "gpu_memory": gpu_memory,
        "cpu_per_gpu": cpu_per_gpu,
        "mem_per_gpu": mem_per_gpu,
        "max_instance_disk_size": max_instance_disk_size,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _classify_error_payload(code: object, msg: object, *, status_code: int) -> AdapterError:
    text = f"{code or ''} {msg or ''}".casefold()
    if any(hint in text for hint in _CAPTCHA_HINTS):
        return AdapterError(status_code=403, captcha=True)
    if any(hint in text for hint in _AUTH_HINTS):
        return AdapterError(status_code=401)
    if any(hint in text for hint in _RATE_LIMIT_HINTS):
        return AdapterError(status_code=429)
    return AdapterError(status_code=status_code)


async def _read_error_preview(response: httpx.Response, limit: int = 2048) -> str:
    """Best-effort bounded preview for 401/403 challenge classification.

    Never loses the HTTP status code when the upstream stream aborts or exceeds *limit*.
    """
    buf = bytearray()
    try:
        async for chunk in response.aiter_bytes(min(limit, 1024)):
            if not chunk:
                continue
            remaining = limit - len(buf)
            if remaining <= 0:
                break
            buf.extend(chunk[:remaining])
            if len(buf) >= limit:
                break
    except (httpx.HTTPError, OSError, ValueError):
        pass
    return buf.decode("utf-8", errors="ignore")


def _extract_optional_nonneg_int(
    row: dict[str, object],
    keys: tuple[str, ...],
    *,
    status_code: int,
) -> tuple[int | None, bool]:
    """Return `(value, conflict)` across synonymous optional count keys."""
    found: list[int] = []
    for key in keys:
        if key not in row or row[key] is None:
            continue
        val = _as_exact_int(row[key])
        if val is None or val < 0:
            raise AdapterError(status_code=status_code)
        found.append(val)
    if not found:
        return None, False
    if len(set(found)) > 1:
        return None, True
    return found[0], False


def _looks_like_challenge_text(text: str) -> bool:
    sample = text[:2048].casefold()
    return any(hint in sample for hint in _CAPTCHA_HINTS) or "<html" in sample


def parse_autodl_regions(
    payload: dict[str, object],
    *,
    status_code: int = 200,
) -> tuple[str, ...]:
    """Extract publicly accessible `region_sign` values from `/api/v1/region/list`."""
    code = payload.get("code")
    if code not in {"Success", "OK"}:
        raise _classify_error_payload(code, payload.get("msg"), status_code=status_code)

    raw_regions = _as_list(payload.get("data"))
    if raw_regions is None or len(raw_regions) > MAX_REGIONS:
        raise AdapterError(status_code=status_code)

    signs: list[str] = []
    seen: set[str] = set()
    for entry in raw_regions:
        row = _as_dict(entry)
        if row is None:
            raise AdapterError(status_code=status_code)
        visible_raw = row.get("visible")
        if visible_raw is not None:
            visible = _as_str(visible_raw)
            if visible is None:
                raise AdapterError(status_code=status_code)
            # Skip enterprise-only regions (e.g. west-X) that return BadRequest for personal users.
            if visible != "all":
                continue
        sign = _as_str(row.get("region_sign"))
        if sign is None or not sign.isascii():
            raise AdapterError(status_code=status_code)
        if sign not in seen:
            seen.add(sign)
            signs.append(sign)

    if not signs:
        raise AdapterError(status_code=status_code)
    return tuple(signs)


def parse_autodl_machines(
    payload: dict[str, object],
    *,
    account_id: str = DEFAULT_ALIAS,
    fetched_at: datetime,
    ttl_seconds: int = AUTODL_DEFAULT_TTL_SECONDS,
    card_tiers: Sequence[int] = _DEFAULT_CARD_TIERS,
    status_code: int = 200,
) -> tuple[tuple[GPUOffer, ...], int]:
    """Parse AutoDL `/api/v1/user/machine/list` JSON into verified `AUTH_READONLY × S3 × P2` offers.

    Returns `(offers, raw_machine_count)` so the caller can determine pagination cleanly.
    """
    if fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must have a timezone")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    clean_account = validate_relay_alias(account_id.strip())

    code = payload.get("code")
    if code != "Success":
        raise _classify_error_payload(code, payload.get("msg"), status_code=status_code)

    data = _as_dict(payload.get("data"))
    if data is None:
        raise AdapterError(status_code=status_code)
    machines = _as_list(data.get("list"))
    if machines is None or len(machines) > MAX_MACHINES_PER_PAGE:
        raise AdapterError(status_code=status_code)

    valid_tiers = tuple(sorted({t for t in card_tiers if type(t) is int and 1 <= t <= 1024}))
    if not valid_tiers or 1 not in valid_tiers:
        raise ValueError("card_tiers must include 1")

    expires_at = fetched_at + timedelta(seconds=ttl_seconds)
    offers: list[GPUOffer] = []

    for raw_machine in machines:
        row = _as_dict(raw_machine)
        if row is None:
            raise AdapterError(status_code=status_code)

        machine_id = _as_str(row.get("machine_id"))
        region_name = _as_str(row.get("region_name"))
        gpu_name_raw = _as_str(row.get("gpu_name"))
        gpu_memory = _as_exact_int(row.get("gpu_memory"))
        gpu_idle_num = _as_exact_int(row.get("gpu_idle_num"))
        payg_price = _as_exact_int(row.get("payg_price"))

        if (
            machine_id is None
            or region_name is None
            or gpu_name_raw is None
            or gpu_memory is None
            or gpu_memory < 0
            or gpu_idle_num is None
            or gpu_idle_num < 0
            or payg_price is None
            or payg_price < 0
        ):
            raise AdapterError(status_code=status_code)

        if gpu_memory == 0:
            # Skip non-GPU CPU-only hosts.
            continue

        gpu_model_norm = normalize_autodl_gpu(gpu_name_raw)
        if not gpu_model_norm:
            raise AdapterError(status_code=status_code)

        payg_enabled = _optional_bool(row, "payg", default=True, status_code=status_code)
        restricted = _optional_bool(
            row, "user_visible_limit", default=False, status_code=status_code
        )
        cpu_per_gpu = _optional_exact_int(row, "cpu_per_gpu", status_code=status_code)
        mem_per_gpu = _optional_exact_int(row, "mem_per_gpu", status_code=status_code)
        disk_bytes = _optional_exact_int(row, "max_instance_disk_size", status_code=status_code)
        if (
            (cpu_per_gpu is not None and cpu_per_gpu < 0)
            or (mem_per_gpu is not None and mem_per_gpu < 0)
            or (disk_bytes is not None and disk_bytes < 0)
        ):
            raise AdapterError(status_code=status_code)

        gpu_total_num, total_conflict = _extract_optional_nonneg_int(
            row, ("gpu_all_num", "gpu_total_num", "gpu_num"), status_code=status_code
        )
        gpu_used_num, used_conflict = _extract_optional_nonneg_int(
            row, ("gpu_order_num", "gpu_used_num"), status_code=status_code
        )
        inventory_conflict = total_conflict or used_conflict
        if gpu_total_num is not None:
            if gpu_idle_num > gpu_total_num:
                inventory_conflict = True
            if gpu_used_num is not None and (
                gpu_used_num > gpu_total_num or gpu_idle_num + gpu_used_num > gpu_total_num
            ):
                inventory_conflict = True

        hourly_per_gpu = Decimal(payg_price) / _MILLIYUAN_DIVISOR
        try:
            micro(hourly_per_gpu)
        except ValueError:
            raise AdapterError(status_code=status_code) from None

        vram_gb = _bytes_to_gb_floor(gpu_memory)
        disk_gb = _bytes_to_gb_floor(disk_bytes) if disk_bytes and disk_bytes > 0 else None
        driver = _as_str(row.get("driver_version"))
        zone = _as_str(row.get("machine_alias"))

        if not payg_enabled or restricted or inventory_conflict or gpu_idle_num == 0:
            counts_to_emit = (1,)
        else:
            counts_to_emit = tuple(t for t in valid_tiers if t <= gpu_idle_num)

        if len(offers) + len(counts_to_emit) > MAX_OFFERS_PER_PAGE:
            raise AdapterError(status_code=status_code)

        for gpu_count in counts_to_emit:
            total_hourly = hourly_per_gpu * Decimal(gpu_count)
            try:
                micro(total_hourly)
            except ValueError:
                raise AdapterError(status_code=status_code) from None

            if restricted or inventory_conflict:
                stock_level = StockLevel.S1
                availability = Availability.UNKNOWN
                avail_count: int | None = None
                count_unit = None
                same_host: bool | None = None
            elif not payg_enabled or gpu_idle_num < gpu_count:
                stock_level = StockLevel.S3
                availability = Availability.UNAVAILABLE
                avail_count = 0 if not payg_enabled else gpu_idle_num
                count_unit = "gpu"
                same_host = True
            else:
                stock_level = StockLevel.S3
                availability = Availability.AVAILABLE
                avail_count = gpu_idle_num
                count_unit = "gpu"
                same_host = True

            total_cpu = f"{cpu_per_gpu * gpu_count}C" if cpu_per_gpu and cpu_per_gpu > 0 else None
            total_ram = (
                _bytes_to_gb_floor(mem_per_gpu * gpu_count)
                if mem_per_gpu and mem_per_gpu > 0
                else None
            )
            digest = _build_digest(
                machine_id=machine_id,
                region_name=region_name,
                gpu_name=gpu_name_raw,
                gpu_count=gpu_count,
                gpu_memory=gpu_memory,
                cpu_per_gpu=cpu_per_gpu,
                mem_per_gpu=mem_per_gpu,
                max_instance_disk_size=disk_bytes,
            )

            try:
                offer = GPUOffer(
                    provider=AUTODL_PROVIDER,
                    product=AUTODL_PRODUCT,
                    account_id=clean_account,
                    region=region_name,
                    zone=zone,
                    offer_id=f"autodl:{machine_id}:{gpu_count}",
                    machine_id=machine_id,
                    config_hash=f"autodl-v1:{digest}",
                    access_mode=AccessMode.AUTH_READONLY,
                    stock_level=stock_level,
                    price_level=PriceLevel.P2,
                    availability=availability,
                    available_count=avail_count,
                    count_unit=count_unit,
                    same_host=same_host,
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
                    disk_note=AUTODL_DISK_NOTE,
                    deep_link=AUTODL_MARKET_URL,
                )
            except Exception as exc:
                raise AdapterError(status_code=status_code) from exc
            offers.append(offer)

    return tuple(offers), len(machines)


def _format_cookie_header(credentials: RelayCredentials) -> str:
    return "; ".join(f"{c.name}={c.value.get_secret_value()}" for c in credentials.cookies)


class AutoDLAdapter(ReadOnlyAdapter):
    """Low-frequency read-only T2 browser-relay adapter for AutoDL container market."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        credentials_getter: CredentialsGetter,
        *,
        machine_list_url: str = AUTODL_MACHINE_LIST_URL,
        region_list_url: str = AUTODL_REGION_LIST_URL,
        app_version: str = AUTODL_DEFAULT_APP_VERSION,
        region_sign_list: Sequence[str] = (),
        region_cache_ttl_seconds: int = AUTODL_REGION_CACHE_TTL_SECONDS,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_pages: int = DEFAULT_MAX_PAGES,
        ttl_seconds: int = AUTODL_DEFAULT_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if (
            ttl_seconds <= 0
            or region_cache_ttl_seconds <= 0
            or not 1 <= page_size <= MAX_MACHINES_PER_PAGE
            or max_pages < 1
        ):
            raise ValueError("Invalid AutoDL adapter limits")
        if not app_version.strip() or not app_version.isascii():
            raise ValueError("Invalid app_version")
        self._client = client
        self._credentials_getter = credentials_getter
        self._machine_list_url = machine_list_url
        self._region_list_url = region_list_url
        self._app_version = app_version.strip()
        self._region_sign_list = tuple(r.strip() for r in region_sign_list if r.strip())
        self._region_cache_ttl_seconds = region_cache_ttl_seconds
        self._cached_region_signs: tuple[str, ...] = ()
        self._region_cache_expires_at: datetime | None = None
        self._page_size = page_size
        self._max_pages = max_pages
        self._ttl_seconds = ttl_seconds
        self._clock = clock

    def _build_request_body(
        self, page_index: int, region_sign_list: Sequence[str]
    ) -> dict[str, object]:
        return {
            "charge_type": "payg",
            "chip_corp": [],
            "cpu_arch": [],
            "date_from": "",
            "date_range": "",
            "date_to": "",
            "default_order": True,
            "gpu_idle_num": 1,
            "gpu_idle_type": "",
            "gpu_type_name": [],
            "instance_disk_size_order": "",
            "machine_tag_name": [],
            "mount_net_disk": False,
            "page_index": page_index,
            "page_size": self._page_size,
            "pay_price_order": "",
            "region_sign": "",
            "region_sign_list": list(region_sign_list),
        }

    async def _send_json_request(
        self,
        method: str,
        initial_url: str,
        *,
        expected_path: str,
        headers: dict[str, str],
        body: dict[str, object] | None = None,
        cookie_header: str = "",
        allow_authorization: bool = False,
    ) -> dict[str, object]:
        url = initial_url
        header_names_lower = {k.lower() for k in headers}

        for hop in range(4):
            if not _allowed_url(url, expected_path=expected_path):
                raise AdapterError(status_code=200)
            try:
                request = self._client.build_request(method, url, json=body, headers=headers)
                # Always control Cookie/Authorization explicitly; never inherit shared client jar.
                request.headers.pop("cookie", None)
                if cookie_header:
                    request.headers["Cookie"] = cookie_header
                if not allow_authorization or "authorization" not in header_names_lower:
                    request.headers.pop("authorization", None)
                if not allow_authorization:
                    for auth_hdr in ("x-token", "x-auth-token", "token"):
                        request.headers.pop(auth_hdr, None)

                response = await self._client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if hop == 3 or not location:
                            raise AdapterError(status_code=200)
                        url = urljoin(url, location)
                        continue
                    if response.status_code in (401, 403):
                        preview = await _read_error_preview(response, limit=2048)
                        is_captcha = _looks_like_challenge_text(preview)
                        raise AdapterError(
                            status_code=response.status_code,
                            captcha=is_captcha,
                        )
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
                    if text.lstrip().startswith("<") and _looks_like_challenge_text(text):
                        raise AdapterError(status_code=403, captcha=True)
                    _check_json_depth(text)
                    parsed: object = json.loads(text, parse_float=Decimal)
                    doc = _as_dict(parsed)
                    if doc is None:
                        raise AdapterError(status_code=200)
                    return doc
                finally:
                    await response.aclose()
            except AdapterError:
                raise
            except httpx.HTTPError:
                raise AdapterError(status_code=None) from None
            except (UnicodeError, ValueError, RecursionError, ArithmeticError):
                raise AdapterError(status_code=200) from None
        raise AdapterError(status_code=200)

    async def _resolve_region_signs(self) -> tuple[str, ...]:
        if self._region_sign_list:
            return self._region_sign_list
        now = self._clock()
        if (
            self._cached_region_signs
            and self._region_cache_expires_at is not None
            and now < self._region_cache_expires_at
        ):
            return self._cached_region_signs

        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": AUTODL_MARKET_URL,
            "User-Agent": "gpu-radar/0.2",
            "appversion": self._app_version,
        }
        doc = await self._send_json_request(
            "GET",
            self._region_list_url,
            expected_path=AUTODL_REGION_LIST_ENDPOINT,
            headers=headers,
            allow_authorization=False,
        )
        signs = parse_autodl_regions(doc)
        self._cached_region_signs = signs
        self._region_cache_expires_at = self._clock() + timedelta(
            seconds=self._region_cache_ttl_seconds
        )
        return signs

    async def _post_page(
        self,
        page_index: int,
        credentials: RelayCredentials,
        region_sign_list: Sequence[str],
    ) -> dict[str, object]:
        body = self._build_request_body(page_index, region_sign_list)
        cookie_header = _format_cookie_header(credentials)
        extra_headers = {k: v.get_secret_value() for k, v in credentials.headers.items()}
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Content-Type": "application/json",
            "Origin": AUTODL_ORIGIN,
            "Referer": AUTODL_MARKET_URL,
            "User-Agent": "gpu-radar/0.2",
            "appversion": self._app_version,
            **extra_headers,
        }
        return await self._send_json_request(
            "POST",
            self._machine_list_url,
            expected_path=AUTODL_ENDPOINT,
            headers=headers,
            body=body,
            cookie_header=cookie_header,
            allow_authorization=True,
        )

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch one page of live AutoDL PAYG machines using locally relayed read-only session."""
        if query.product != AUTODL_PRODUCT or query.credential_scope == "public":
            raise AdapterError(status_code=None)
        try:
            account_alias = validate_relay_alias(query.credential_scope)
        except ValueError:
            raise AdapterError(status_code=None) from None

        if query.page is None:
            page_index = 1
        elif query.page.isascii() and query.page.isdigit():
            page_index = int(query.page)
            if not 1 <= page_index <= self._max_pages:
                raise AdapterError(status_code=200)
        else:
            raise AdapterError(status_code=200)

        try:
            credentials = self._credentials_getter(account_alias)
        except SecretStoreUnavailable:
            raise AdapterError(status_code=401) from None
        if credentials is None or (not credentials.cookies and not credentials.headers):
            raise AdapterError(status_code=401)

        region_signs = await self._resolve_region_signs()
        payload = await self._post_page(page_index, credentials, region_signs)
        offers, raw_count = parse_autodl_machines(
            payload,
            account_id=account_alias,
            fetched_at=self._clock(),
            ttl_seconds=self._ttl_seconds,
        )
        if query.region not in {"", "all"}:
            offers = tuple(item for item in offers if item.region == query.region)

        data_obj = _as_dict(payload.get("data"))
        max_page = (
            _optional_exact_int(data_obj, "max_page", status_code=200)
            if data_obj is not None
            else None
        )
        result_total = (
            _optional_exact_int(data_obj, "result_total", status_code=200)
            if data_obj is not None
            else None
        )
        if max_page is not None and max_page < 0:
            raise AdapterError(status_code=200)
        if result_total is not None and result_total < 0:
            raise AdapterError(status_code=200)
        if (
            result_total is not None and result_total > 0 and page_index == 1 and raw_count == 0
        ) or (max_page is not None and max_page > 0 and page_index == 1 and raw_count == 0):
            raise AdapterError(status_code=200)

        has_more = raw_count >= self._page_size
        if max_page is not None:
            has_more = page_index < max_page
        elif result_total is not None:
            has_more = page_index * self._page_size < result_total

        if has_more and page_index < self._max_pages:
            return OfferPage(offers=offers, next_page=str(page_index + 1), complete=True)
        if has_more:
            return OfferPage(offers=offers, next_page=None, complete=False)
        return OfferPage(offers=offers, next_page=None, complete=True)

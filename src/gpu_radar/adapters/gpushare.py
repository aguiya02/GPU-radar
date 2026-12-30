"""Read-only T2 browser-relay adapter for GpuShare (恒源云 gpushare.com) GPU market.

Verified against live gpushare.com web console read-only endpoint (session via local relay):
- GET https://api.gpushare.com/app/api/market/machine/list
  Headers: Authorization: Bearer <gpu_share_token> (from local keyring RelayCredentials)
  Response: {"status": 0, "msg": "请求成功", "data": {"list": [...], "total": N}}
  Pricing: `skuList[skuName=="payg"].price` in CNY per GPU-hour (exact Decimal, P2).
  Stock: `gpuNum - gpuUsed` per physical host (`machineId`), verified S3 same-host counts.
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
from gpu_radar.core.relay import (
    DEFAULT_ALIAS,
    RelayCredentials,
    SecretStoreUnavailable,
    validate_relay_alias,
)

GPUSHARE_PROVIDER: Final[str] = "gpushare"
GPUSHARE_PRODUCT: Final[str] = "gpushare"
GPUSHARE_ENDPOINT: Final[str] = "/app/api/market/machine/list"
GPUSHARE_MACHINE_LIST_URL: Final[str] = "https://api.gpushare.com/app/api/market/machine/list"
GPUSHARE_CONSOLE_URL: Final[str] = "https://gpushare.com/store"
GPUSHARE_ORIGIN: Final[str] = "https://gpushare.com"
GPUSHARE_REFERER: Final[str] = "https://gpushare.com/store"
GPUSHARE_DEFAULT_TTL_SECONDS: Final[int] = 180
GPUSHARE_DISK_NOTE: Final[str] = "含默认系统盘与免费数据盘，扩容存储与超额流量按平台规则另计"

MAX_JSON_BYTES: Final[int] = 4 * 1024 * 1024
MAX_JSON_DEPTH: Final[int] = 32
MAX_LABEL_LEN: Final[int] = 128
MAX_MACHINES_PER_PAGE: Final[int] = 200
MAX_OFFERS_PER_PAGE: Final[int] = 1024
DEFAULT_PAGE_SIZE: Final[int] = 50
DEFAULT_MAX_PAGES: Final[int] = 2
_GIB: Final[int] = 1024 * 1024 * 1024
_DEFAULT_CARD_TIERS: Final[tuple[int, ...]] = (1, 2, 4, 8)

_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({"api.gpushare.com", "api.gpushare.com:443"})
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
    "auth",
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


def default_gpushare_query(
    region: str = "all",
    *,
    account_id: str = DEFAULT_ALIAS,
) -> OfferQuery:
    """Build the canonical T2 relay query key for GpuShare (product matches RELAY_PROVIDERS)."""
    cleaned = validate_relay_alias(account_id.strip())
    return OfferQuery(
        product=GPUSHARE_PRODUCT,
        credential_scope=cleaned,
        region=region,
        endpoint=GPUSHARE_ENDPOINT,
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
        and parts.path == GPUSHARE_ENDPOINT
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


def _optional_int_or_digits(
    mapping: dict[str, object], key: str, *, status_code: int
) -> int | None:
    if key not in mapping or mapping[key] is None:
        return None
    val = mapping[key]
    if type(val) is int:
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        if stripped.isascii() and stripped.isdigit() and len(stripped) <= 24:
            return int(stripped)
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
    """Conservative whole-GiB floor from labels such as '24 GB', '48 GB', or '80 GB'."""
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


def normalize_gpushare_gpu(raw_name: str) -> str:
    """Normalize GpuShare GPU labels while preserving meaningful variants."""
    cleaned = " ".join(raw_name.strip().split())
    cleaned = _MODEL_PREFIX_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def _build_digest(
    *,
    machine_id: str,
    region_name: str,
    gpu_name: str,
    gpu_count: int,
    vram_gb: int | None,
    cpu_cores: int | None,
    ram_gb: int | None,
) -> str:
    payload = {
        "machine_id": machine_id,
        "region_name": region_name,
        "gpu_name": gpu_name,
        "gpu_count": gpu_count,
        "vram_gb": vram_gb,
        "cpu_cores": cpu_cores,
        "ram_gb": ram_gb,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _classify_error_payload(status: object, msg: object, *, status_code: int) -> AdapterError:
    if status in (401, "401"):
        return AdapterError(status_code=401)
    if status in (429, "429"):
        return AdapterError(status_code=429)
    text = f"{status or ''} {msg or ''}".casefold()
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


def _looks_like_challenge_text(text: str) -> bool:
    sample = text[:2048].casefold()
    return any(hint in sample for hint in _CAPTCHA_HINTS) or "<html" in sample


def parse_gpushare_machines(
    payload: dict[str, object],
    *,
    account_id: str = DEFAULT_ALIAS,
    fetched_at: datetime,
    ttl_seconds: int = GPUSHARE_DEFAULT_TTL_SECONDS,
    card_tiers: Sequence[int] = _DEFAULT_CARD_TIERS,
    status_code: int = 200,
) -> tuple[tuple[GPUOffer, ...], int, int | None]:
    """Parse GpuShare `/app/api/market/machine/list` JSON into `AUTH_READONLY × S3 × P2` offers.

    Returns `(offers, raw_machine_count, total_count)`.
    """
    if fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must have a timezone")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    clean_account = validate_relay_alias(account_id.strip())

    resp_status = payload.get("status")
    if type(resp_status) is bool or resp_status not in (0, "0"):
        raise _classify_error_payload(resp_status, payload.get("msg"), status_code=status_code)

    data = _as_dict(payload.get("data"))
    if data is None:
        raise AdapterError(status_code=status_code)
    machines = _as_list(data.get("list"))
    if machines is None or len(machines) > MAX_MACHINES_PER_PAGE:
        raise AdapterError(status_code=status_code)
    total_count = _optional_exact_int(data, "total", status_code=status_code)

    valid_tiers = tuple(sorted({t for t in card_tiers if type(t) is int and 1 <= t <= 1024}))
    if not valid_tiers or 1 not in valid_tiers:
        raise ValueError("card_tiers must include 1")

    expires_at = fetched_at + timedelta(seconds=ttl_seconds)
    offers: list[GPUOffer] = []

    for raw_machine in machines:
        row = _as_dict(raw_machine)
        if row is None:
            raise AdapterError(status_code=status_code)

        machine_id = _as_str(row.get("machineId"))
        netdisk = _as_dict(row.get("netdisk"))
        region_name = (
            _as_str(row.get("regionName"))
            or _as_str(row.get("regionId"))
            or (_as_str(netdisk.get("name")) if netdisk is not None else None)
            or "默认区"
        )
        gpu_num = _as_exact_int(row.get("gpuNum"))
        gpu_used = _as_exact_int(row.get("gpuUsed"))
        base_info = _as_dict(row.get("baseInfo"))
        sku_list = _as_list(row.get("skuList"))

        if (
            machine_id is None
            or not machine_id.isascii()
            or gpu_num is None
            or gpu_num < 0
            or gpu_used is None
            or gpu_used < 0
            or base_info is None
            or sku_list is None
        ):
            raise AdapterError(status_code=status_code)

        if gpu_num == 0:
            continue

        payg_sku: dict[str, object] | None = None
        for sku_item in sku_list:
            sku = _as_dict(sku_item)
            if sku is None:
                raise AdapterError(status_code=status_code)
            if _as_str(sku.get("skuName")) == "payg":
                payg_sku = sku
                break
        if payg_sku is None:
            # Skip non-PAYG (subscription-only) hosts.
            continue

        hourly_per_gpu = _as_exact_decimal(payg_sku.get("price"))
        if hourly_per_gpu is None or hourly_per_gpu < 0:
            raise AdapterError(status_code=status_code)
        try:
            micro(hourly_per_gpu)
        except ValueError:
            raise AdapterError(status_code=status_code) from None

        gpu_name_raw = _as_str(base_info.get("gpuName")) or _as_str(row.get("gpuName"))
        if gpu_name_raw is None:
            raise AdapterError(status_code=status_code)
        gpu_model_norm = normalize_gpushare_gpu(gpu_name_raw)
        if not gpu_model_norm:
            raise AdapterError(status_code=status_code)

        payg_enable = _optional_exact_int(payg_sku, "enable", status_code=status_code)
        payg_status = _optional_exact_int(payg_sku, "status", status_code=status_code)
        payg_enabled = (payg_enable in (None, 1)) and (payg_status in (None, 1))
        is_online = _optional_bool(row, "isOnline", default=True, status_code=status_code)
        row_status = _optional_exact_int(row, "status", status_code=status_code)
        host_online = is_online and (row_status in (None, 1))

        idle_gpus = max(0, gpu_num - gpu_used) if (host_online and payg_enabled) else 0
        vram_gb = _parse_vram_gb_floor(_as_str(base_info.get("gpuMemory")))
        cpu_core_num = _optional_exact_int(base_info, "cpuCoreNum", status_code=status_code)
        mem_bytes = _optional_int_or_digits(base_info, "memoryTotal", status_code=status_code)
        if (cpu_core_num is not None and cpu_core_num < 0) or (
            mem_bytes is not None and mem_bytes < 0
        ):
            raise AdapterError(status_code=status_code)

        driver = _as_str(base_info.get("gpuDriverVersion"))
        zone = _as_str(row.get("machineName"))

        counts_to_emit = tuple(t for t in valid_tiers if t <= idle_gpus) if idle_gpus > 0 else (1,)
        if len(offers) + len(counts_to_emit) > MAX_OFFERS_PER_PAGE:
            raise AdapterError(status_code=status_code)

        for gpu_count in counts_to_emit:
            total_hourly = hourly_per_gpu * Decimal(gpu_count)
            try:
                micro(total_hourly)
            except ValueError:
                raise AdapterError(status_code=status_code) from None

            availability = (
                Availability.AVAILABLE if idle_gpus >= gpu_count else Availability.UNAVAILABLE
            )
            avail_count = idle_gpus if availability == Availability.AVAILABLE else 0

            alloc_cpu = (
                (cpu_core_num * gpu_count) // gpu_num if cpu_core_num and cpu_core_num > 0 else None
            )
            total_cpu = f"{alloc_cpu}C" if alloc_cpu and alloc_cpu > 0 else None
            alloc_ram = (
                ((mem_bytes * gpu_count) // gpu_num) // _GIB
                if mem_bytes and mem_bytes > 0
                else None
            )
            total_ram = alloc_ram if alloc_ram and alloc_ram > 0 else None

            digest = _build_digest(
                machine_id=machine_id,
                region_name=region_name,
                gpu_name=gpu_name_raw,
                gpu_count=gpu_count,
                vram_gb=vram_gb,
                cpu_cores=alloc_cpu,
                ram_gb=total_ram,
            )

            try:
                offer = GPUOffer(
                    provider=GPUSHARE_PROVIDER,
                    product=GPUSHARE_PRODUCT,
                    account_id=clean_account,
                    region=region_name,
                    zone=zone,
                    offer_id=f"gpushare:{machine_id}:{gpu_count}",
                    machine_id=machine_id,
                    config_hash=f"gpushare-v1:{digest}",
                    access_mode=AccessMode.AUTH_READONLY,
                    stock_level=StockLevel.S3,
                    price_level=PriceLevel.P2,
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
                    disk_gb=None,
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
                    disk_note=GPUSHARE_DISK_NOTE,
                    deep_link=GPUSHARE_CONSOLE_URL,
                )
            except Exception as exc:
                raise AdapterError(status_code=status_code) from exc
            offers.append(offer)

    return tuple(offers), len(machines), total_count


def _format_cookie_header(credentials: RelayCredentials) -> str:
    return "; ".join(f"{c.name}={c.value.get_secret_value()}" for c in credentials.cookies)


def _extract_authorization_header(credentials: RelayCredentials) -> str | None:
    auth_secret = credentials.headers.get("authorization")
    if auth_secret is not None:
        val = auth_secret.get_secret_value().strip()
        if val:
            return val if val.lower().startswith("bearer ") else f"Bearer {val}"
    for cookie in credentials.cookies:
        if cookie.name.lower() == "gpu_share_token":
            val = cookie.value.get_secret_value().strip()
            if val:
                return val if val.lower().startswith("bearer ") else f"Bearer {val}"
    return None


class GpushareAdapter(ReadOnlyAdapter):
    """Low-frequency read-only T2 browser-relay adapter for GpuShare container market."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        credentials_getter: CredentialsGetter,
        *,
        machine_list_url: str = GPUSHARE_MACHINE_LIST_URL,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_pages: int = DEFAULT_MAX_PAGES,
        ttl_seconds: int = GPUSHARE_DEFAULT_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if ttl_seconds <= 0 or not 1 <= page_size <= MAX_MACHINES_PER_PAGE or max_pages < 1:
            raise ValueError("Invalid GpuShare adapter limits")
        self._client = client
        self._credentials_getter = credentials_getter
        self._machine_list_url = machine_list_url
        self._page_size = page_size
        self._max_pages = max_pages
        self._ttl_seconds = ttl_seconds
        self._clock = clock

    async def _get_page(
        self, page_index: int, credentials: RelayCredentials, authorization: str
    ) -> dict[str, object]:
        url = self._machine_list_url
        params: dict[str, str | int] | None = {
            "ps": self._page_size,
            "pn": page_index,
            "minGpuNum": 1,
            "vmType": "docker",
        }
        cookie_header = _format_cookie_header(credentials)

        for hop in range(4):
            if not _allowed_url(url):
                raise AdapterError(status_code=200)
            try:
                headers = {
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Origin": GPUSHARE_ORIGIN,
                    "Referer": GPUSHARE_REFERER,
                    "User-Agent": "gpu-radar/0.2",
                    "Authorization": authorization,
                }
                request = self._client.build_request("GET", url, params=params, headers=headers)
                # Always source Cookie/Authorization strictly from RelayCredentials.
                request.headers.pop("cookie", None)
                if cookie_header:
                    request.headers["Cookie"] = cookie_header

                response = await self._client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if hop == 3 or not location:
                            raise AdapterError(status_code=200)
                        url = urljoin(url, location)
                        params = None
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

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch one page of live GpuShare PAYG machines using locally relayed session."""
        if query.product != GPUSHARE_PRODUCT or query.credential_scope == "public":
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
        if credentials is None:
            raise AdapterError(status_code=401)
        authorization = _extract_authorization_header(credentials)
        if authorization is None:
            raise AdapterError(status_code=401)

        payload = await self._get_page(page_index, credentials, authorization)
        offers, raw_count, total_count = parse_gpushare_machines(
            payload,
            account_id=account_alias,
            fetched_at=self._clock(),
            ttl_seconds=self._ttl_seconds,
        )
        if query.region not in {"", "all"}:
            offers = tuple(item for item in offers if item.region == query.region)

        if total_count is not None and total_count < 0:
            raise AdapterError(status_code=200)
        if (
            total_count is not None
            and raw_count == 0
            and (page_index - 1) * self._page_size < total_count
        ):
            raise AdapterError(status_code=200)

        if total_count is not None:
            has_more = page_index * self._page_size < total_count
        else:
            has_more = raw_count >= self._page_size

        if has_more and page_index < self._max_pages:
            return OfferPage(offers=offers, next_page=str(page_index + 1), complete=True)
        if has_more:
            return OfferPage(offers=offers, next_page=None, complete=False)
        return OfferPage(offers=offers, next_page=None, complete=True)

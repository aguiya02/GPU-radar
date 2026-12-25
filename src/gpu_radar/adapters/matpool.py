"""Read-only adapter for MatPool (matpool.com) public GPU market JSON-LD."""

from __future__ import annotations

import base64
import binascii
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
from gpu_radar.db.writer import micro

MATPOOL_PROVIDER: Final[str] = "matpool"
MATPOOL_PRODUCT: Final[str] = "matpool_gpu"
MATPOOL_ENDPOINT: Final[str] = "/host-market/gpu"
MATPOOL_MARKET_URL: Final[str] = "https://matpool.com/host-market/gpu"
MATPOOL_DEFAULT_TTL_SECONDS: Final[int] = 180
MATPOOL_DISK_NOTE: Final[str] = "含默认系统盘、免费基础网盘与公共镜像，网盘超额扩容另计"
_MILLICENT_SCALE: Final[Decimal] = Decimal("100000")

_JSON_LD_RE: Final[re.Pattern[str]] = re.compile(
    r"<script\b[^>]*\btype\s*=\s*['\"]application/ld\+json['\"][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_REGION_RE: Final[re.Pattern[str]] = re.compile(r"(\d+区)")
_VRAM_RE: Final[re.Pattern[str]] = re.compile(r"显存\s*(\d+)\s*GB", re.IGNORECASE)
_NAME_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^(.*?)\s*\d+区\b")
_MODEL_STRIP_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:NVIDIA\s+)?(?:GeForce\s+|Tesla\s+)?",
    re.IGNORECASE,
)
_INCLUDED_EXTRAS: Final[ExtraCosts] = ExtraCosts(
    included_items=frozenset({"disk_cost", "network_cost", "image_cost", "one_off_cost"})
)


def default_matpool_query(region: str = "all") -> OfferQuery:
    """Build the canonical public query key for MatPool GPU market listings."""
    return OfferQuery(
        product=MATPOOL_PRODUCT,
        credential_scope="public",
        region=region,
        endpoint=MATPOOL_ENDPOINT,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_BLOCKS = 32
MAX_OFFERS = 1024
MAX_SKU = 8192


def _market(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        url.isascii()
        and all(32 < ord(c) < 127 for c in url)
        and parts.scheme == "https"
        and parts.netloc.lower()
        in {"matpool.com", "www.matpool.com", "matpool.com:443", "www.matpool.com:443"}
        and parts.path in (MATPOOL_ENDPOINT, MATPOOL_ENDPOINT + "/")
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


def _decode_sku(raw_sku: str | None) -> dict[str, object] | None:
    if raw_sku is None:
        return None
    if len(raw_sku) > MAX_SKU:
        raise AdapterError(status_code=200)
    padded = raw_sku + "=" * (-len(raw_sku) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        decoded_obj: object = json.loads(decoded_bytes.decode("utf-8"), parse_float=Decimal)
    except (UnicodeError, binascii.Error, ValueError, RecursionError):
        raise AdapterError(status_code=200) from None
    return _as_dict(decoded_obj)


def _normalize_gpu_model(name: str | None, sku: dict[str, object] | None) -> str | None:
    if name is not None:
        match = _NAME_PREFIX_RE.match(name)
        if match is not None:
            candidate = " ".join(match.group(1).split())
            if candidate:
                return candidate
    if sku is not None:
        raw_model = _as_str(sku.get("gpu_model"))
        if raw_model is not None:
            cleaned = _MODEL_STRIP_RE.sub("", raw_model)
            cleaned = re.sub(r"-(?:PCIE|SXM\d?)-\d+GB$", "", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r"-\d+GB$", "", cleaned, flags=re.IGNORECASE)
            cleaned = " ".join(cleaned.split())
            if cleaned:
                return cleaned
    return None


def _extract_region(name: str | None, sku: dict[str, object] | None) -> str | None:
    if name is not None:
        match = _REGION_RE.search(name)
        if match is not None:
            return match.group(1)
    if sku is not None:
        domain = _as_exact_int(sku.get("domain"))
        if domain is not None:
            return f"domain-{domain}"
    return None


def _extract_vram_gb(description: str | None, sku: dict[str, object] | None) -> int | None:
    if description is not None:
        match = _VRAM_RE.search(description)
        if match is not None:
            gb = int(match.group(1))
            if gb > 0:
                return gb
    if sku is not None:
        ram_mb = _as_exact_int(sku.get("gpu_ram_mb"))
        if ram_mb is not None and ram_mb > 0:
            gb = round(ram_mb / 1024)
            return gb if gb > 0 else 1
    return None


def _parse_availability(raw_value: str | None) -> Availability:
    if raw_value is None:
        return Availability.UNKNOWN
    if raw_value.startswith(("https://schema.org/", "http://schema.org/")):
        raw_value = raw_value.split("/", 3)[3]
    tail = raw_value.lower()
    if tail == "instock":
        return Availability.AVAILABLE
    if tail in {"outofstock", "soldout", "discontinued"}:
        return Availability.UNAVAILABLE
    return Availability.UNKNOWN


def _extract_price(
    offer_obj: dict[str, object], sku: dict[str, object] | None, *, status_code: int
) -> tuple[Decimal | None, str]:
    currency = _as_str(offer_obj.get("priceCurrency")) or "UNKNOWN"
    offer_price = _as_decimal(offer_obj.get("price"))
    if offer_price is None:
        spec = _as_dict(offer_obj.get("priceSpecification"))
        if spec is not None:
            offer_price = _as_decimal(spec.get("price"))
            currency = _as_str(spec.get("priceCurrency")) or currency

    sku_price: Decimal | None = None
    if sku is not None:
        millicent = _as_exact_int(sku.get("price_millicent"))
        if millicent is not None and millicent < 0:
            raise AdapterError(status_code=status_code)
        if millicent is not None:
            sku_price = Decimal(millicent) / _MILLICENT_SCALE

    if offer_price is not None and sku_price is not None and offer_price != sku_price:
        raise AdapterError(status_code=status_code)

    final_price = offer_price if offer_price is not None else sku_price
    if final_price is not None:
        if final_price < 0:
            raise AdapterError(status_code=status_code)
        try:
            micro(final_price)
        except ValueError:
            raise AdapterError(status_code=status_code) from None
    return final_price, currency


def _build_identity_digest(
    *,
    region: str,
    gpu_model_norm: str,
    vram_gb: int | None,
    driver: str | None,
    sku: dict[str, object] | None,
) -> str:
    payload = {
        "region": region,
        "gpu_model_norm": gpu_model_norm,
        "vram_gb": vram_gb,
        "driver": driver,
        "domain": _as_exact_int(sku.get("domain")) if sku is not None else None,
        "machine_category": _as_exact_int(sku.get("machine_category")) if sku is not None else None,
        "group_id": _as_exact_int(sku.get("group_id")) if sku is not None else None,
        "gpu_model_raw": _as_str(sku.get("gpu_model")) if sku is not None else None,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def parse_matpool_html(
    html_text: str,
    *,
    fetched_at: datetime,
    ttl_seconds: int = MATPOOL_DEFAULT_TTL_SECONDS,
    status_code: int = 200,
) -> tuple[GPUOffer, ...]:
    """Parse MatPool public market HTML JSON-LD into verified GPUOffer tuples."""
    if fetched_at.utcoffset() is None:
        raise ValueError("fetched_at must have a timezone")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")

    if len(html_text.encode("utf-8")) > MAX_PAGE_BYTES:
        raise AdapterError(status_code=status_code)
    item_elements: list[object] | None = None
    identified = False
    for index, block in enumerate(_JSON_LD_RE.finditer(html_text)):
        if index >= MAX_BLOCKS:
            raise AdapterError(status_code=status_code)
        try:
            parsed: object = json.loads(block.group(1).strip(), parse_float=Decimal)
        except (ValueError, RecursionError, ArithmeticError):
            raise AdapterError(status_code=status_code) from None
        doc = _as_dict(parsed)
        if doc is None or _as_str(doc.get("@type")) != "ItemList":
            continue
        elements = _as_list(doc.get("itemListElement"))
        if item_elements is not None or not elements or len(elements) > MAX_OFFERS:
            raise AdapterError(status_code=status_code)
        if "numberOfItems" in doc and _as_exact_int(doc["numberOfItems"]) != len(elements):
            raise AdapterError(status_code=status_code)
        if doc.get("@context", "https://schema.org") not in (
            "https://schema.org",
            "https://schema.org/",
            "http://schema.org",
            "http://schema.org/",
        ):
            raise AdapterError(status_code=status_code)
        if "url" in doc:
            if not _market(_as_str(doc["url"]) or ""):
                raise AdapterError(status_code=status_code)
            identified = True
        item_elements = elements
    if not item_elements:
        raise AdapterError(status_code=status_code)

    expires_at = fetched_at + timedelta(seconds=ttl_seconds)
    offers: list[GPUOffer] = []

    for element in item_elements:
        entry = _as_dict(element)
        if entry is None:
            raise AdapterError(status_code=status_code)
        product = _as_dict(entry.get("item"))
        if product is None:
            raise AdapterError(status_code=status_code)
        offer_obj = _as_dict(product.get("offers"))
        if offer_obj is None:
            raise AdapterError(status_code=status_code)

        if (
            entry.get("@type", "ListItem") != "ListItem"
            or product.get("@type", "Product") != "Product"
            or offer_obj.get("@type", "Offer") != "Offer"
        ):
            raise AdapterError(status_code=status_code)
        if "url" in product and not _market(_as_str(product["url"]) or ""):
            raise AdapterError(status_code=status_code)
        name = _as_str(product.get("name"))
        description = _as_str(product.get("description"))
        raw_sku = product.get("sku")
        if isinstance(raw_sku, str) and len(raw_sku) > MAX_SKU:
            raise AdapterError(status_code=status_code)
        sku = _decode_sku(_as_str(raw_sku))

        gpu_model_norm = _normalize_gpu_model(name, sku)
        region = _extract_region(name, sku)
        if gpu_model_norm is None or region is None:
            raise AdapterError(status_code=status_code)

        vram_gb = _extract_vram_gb(description, sku)
        driver = _as_str(sku.get("driver_version")) if sku is not None else None
        availability = _parse_availability(_as_str(offer_obj.get("availability")))
        price, currency = _extract_price(offer_obj, sku, status_code=status_code)
        sku_hourly = (
            sku is not None
            and sku.get("version") == "v5"
            and _as_exact_int(sku.get("price_millicent")) is not None
        )
        hourly = sku_hourly or "按小时" in (description or "") or "元/小时" in (description or "")
        verified = (identified or "url" in product) and hourly and currency != "UNKNOWN"

        digest = _build_identity_digest(
            region=region,
            gpu_model_norm=gpu_model_norm,
            vram_gb=vram_gb,
            driver=driver,
            sku=sku,
        )
        cny_hourly = price if currency == "CNY" else None

        try:
            offer = GPUOffer(
                provider=MATPOOL_PROVIDER,
                product=MATPOOL_PRODUCT,
                account_id=None,
                region=region,
                zone=None,
                offer_id=f"matpool:{digest}",
                machine_id=None,
                config_hash=f"matpool-v5:{digest}",
                access_mode=AccessMode.PUBLIC,
                stock_level=StockLevel.S2,
                price_level=PriceLevel.P2 if verified else PriceLevel.P1,
                availability=availability,
                available_count=None,
                count_unit=None,
                same_host=True,
                gpu_model_norm=gpu_model_norm,
                vram_gb=vram_gb,
                gpu_count=1,
                driver=driver,
                currency=currency,
                billing_type="on_demand" if hourly else "unknown",
                price_basis=PriceBasis.PER_GPU,
                raw_price=price,
                billing_granularity=1,
                minimum_duration=0,
                setup_time_estimate=0,
                price_cny_per_gpu_hour=cny_hourly,
                total_cny_per_hour=cny_hourly,
                extra_costs=_INCLUDED_EXTRAS,
                stock_expires_at=expires_at,
                price_expires_at=expires_at,
                fetched_at=fetched_at,
                expires_at=expires_at,
                disk_note=MATPOOL_DISK_NOTE,
                deep_link=MATPOOL_MARKET_URL,
            )
        except Exception as exc:
            raise AdapterError(status_code=status_code) from exc
        offers.append(offer)

    return tuple(offers)


class MatPoolAdapter(ReadOnlyAdapter):
    """Public, no-login read-only adapter for MatPool GPU market listings."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        market_url: str = MATPOOL_MARKET_URL,
        ttl_seconds: int = MATPOOL_DEFAULT_TTL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._client = client
        self._market_url = market_url
        self._ttl_seconds = ttl_seconds
        self._clock = clock

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        """Fetch and parse one snapshot of MatPool public GPU market offers."""
        if query.product != MATPOOL_PRODUCT or query.page is not None:
            raise AdapterError(status_code=None)

        url = self._market_url
        for hop in range(4):
            if not _market(url):
                raise AdapterError(status_code=200)
            try:
                request = self._client.build_request(
                    "GET",
                    url,
                    headers={
                        "Accept": "text/html,application/xhtml+xml",
                        "Accept-Language": "zh-CN,zh;q=0.9",
                        "User-Agent": "gpu-radar/0.1",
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
                        and int(content_len) > MAX_PAGE_BYTES
                    ):
                        raise AdapterError(status_code=200)
                    data = bytearray()
                    async for chunk in response.aiter_bytes(65536):
                        if (
                            len(data) + len(chunk) > MAX_PAGE_BYTES
                            or response.num_bytes_downloaded > MAX_PAGE_BYTES
                        ):
                            raise AdapterError(status_code=200)
                        data.extend(chunk)
                    offers = parse_matpool_html(
                        data.decode("utf-8"),
                        fetched_at=self._clock(),
                        ttl_seconds=self._ttl_seconds,
                    )
                    break
                finally:
                    await response.aclose()
            except httpx.HTTPError:
                raise AdapterError(status_code=None) from None
            except (ArithmeticError, ValueError, RecursionError):
                raise AdapterError(status_code=200) from None
        else:
            raise AdapterError(status_code=200)
        if query.region not in {"", "all"}:
            offers = tuple(item for item in offers if item.region == query.region)

        return OfferPage(offers=offers, next_page=None)

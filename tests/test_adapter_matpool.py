import base64
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import respx

from gpu_radar.adapters.base import AdapterError, OfferQuery
from gpu_radar.adapters.matpool import (
    MATPOOL_MARKET_URL,
    MatPoolAdapter,
    default_matpool_query,
    parse_matpool_html,
)
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import AccessMode, Availability, PriceLevel, StockLevel
from gpu_radar.core.pricing import calculate_task_cost

NOW = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def _b64_sku(payload: dict[str, object], *, strip_padding: bool = False) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    return encoded.rstrip("=") if strip_padding else encoded


def _sample_html() -> str:
    sku_a30_580 = _b64_sku(
        {
            "version": "v5",
            "domain": 0,
            "machine_category": 0,
            "gpu_model": "NVIDIA A30",
            "driver_version": "580",
            "cuda_version": "",
            "price_millicent": 219000,
            "group_id": 0,
            "gpu_ram_mb": 24576,
        }
    )
    sku_a30_470 = _b64_sku(
        {
            "version": "v5",
            "domain": 0,
            "machine_category": 0,
            "gpu_model": "NVIDIA A30",
            "driver_version": "470",
            "cuda_version": "",
            "price_millicent": 219000,
            "group_id": 0,
            "gpu_ram_mb": 24576,
        }
    )
    sku_4090_unpadded = _b64_sku(
        {
            "version": "v5",
            "domain": 17,
            "machine_category": 0,
            "gpu_model": "NVIDIA GeForce RTX 4090",
            "driver_version": "595",
            "cuda_version": "",
            "price_millicent": 220000,
            "group_id": 0,
            "gpu_ram_mb": 24564,
        },
        strip_padding=True,
    )
    doc = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": "矩池云 GPU 云服务器",
        "url": MATPOOL_MARKET_URL,
        "numberOfItems": 3,
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": 1,
                "item": {
                    "@type": "Product",
                    "name": "A30 1区 GPU 云服务器",
                    "description": "显存 24GB，按小时计费",
                    "url": MATPOOL_MARKET_URL,
                    "sku": sku_a30_580,
                    "offers": {
                        "@type": "Offer",
                        "price": 2.19,
                        "priceCurrency": "CNY",
                        "availability": "https://schema.org/InStock",
                    },
                },
            },
            {
                "@type": "ListItem",
                "position": 2,
                "item": {
                    "@type": "Product",
                    "name": "A30 1区 GPU 云服务器",
                    "description": "显存 24GB，按小时计费",
                    "url": MATPOOL_MARKET_URL,
                    "sku": sku_a30_470,
                    "offers": {
                        "@type": "Offer",
                        "price": 2.19,
                        "priceCurrency": "CNY",
                        "availability": "https://schema.org/OutOfStock",
                    },
                },
            },
            {
                "@type": "ListItem",
                "position": 3,
                "item": {
                    "@type": "Product",
                    "name": "RTX 4090 17区 GPU 云服务器",
                    "description": "显存 24GB，按小时计费",
                    "url": MATPOOL_MARKET_URL,
                    "sku": sku_4090_unpadded,
                    "offers": {
                        "@type": "Offer",
                        "price": 2.2,
                        "priceCurrency": "CNY",
                        "availability": "https://schema.org/OutOfStock",
                    },
                },
            },
        ],
    }
    return (
        "<!doctype html><html><head>"
        f'<script type="application/ld+json">{json.dumps(doc, ensure_ascii=False)}</script>'
        "</head><body></body></html>"
    )


def test_parse_matpool_html_maps_evidence_pricing_and_distinct_drivers() -> None:
    offers = parse_matpool_html(_sample_html(), fetched_at=NOW, ttl_seconds=180)
    assert len(offers) == 3

    a30_live, a30_sold_out, rtx_4090 = offers

    assert a30_live.provider == "matpool"
    assert a30_live.product == "matpool_gpu"
    assert a30_live.region == "1区"
    assert a30_live.gpu_model_norm == "A30"
    assert a30_live.vram_gb == 24
    assert a30_live.driver == "580"
    assert a30_live.access_mode == AccessMode.PUBLIC
    assert a30_live.stock_level == StockLevel.S2
    assert a30_live.price_level == PriceLevel.P2
    assert a30_live.availability == Availability.AVAILABLE
    assert a30_live.available_count is None
    assert a30_live.raw_price == Decimal("2.19")
    assert a30_live.stock_expires_at == NOW + timedelta(seconds=180)
    assert a30_live.deep_link == MATPOOL_MARKET_URL

    # Same GPU + same region with different driver versions must keep distinct IDs.
    assert a30_sold_out.driver == "470"
    assert a30_sold_out.offer_id != a30_live.offer_id
    assert a30_sold_out.config_hash != a30_live.config_hash

    # Unpadded base64 SKU must decode cleanly.
    assert rtx_4090.region == "17区"
    assert rtx_4090.gpu_model_norm == "RTX 4090"
    assert rtx_4090.driver == "595"
    assert rtx_4090.raw_price == Decimal("2.2")

    # Evidence & pricing integration checks.
    assert evaluate_evidence(a30_live, now=NOW).section == "实时有货榜"
    assert evaluate_evidence(a30_sold_out, now=NOW).section == "参考区"
    assert evaluate_evidence(rtx_4090, now=NOW).section == "参考区"

    cost = calculate_task_cost(a30_live, 120)
    assert cost.complete
    assert cost.eligible_for_ranking
    assert cost.effective_task_cost == Decimal("4.38")


@pytest.mark.asyncio
async def test_adapter_fetch_and_region_filter() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(MATPOOL_MARKET_URL).mock(return_value=httpx.Response(200, text=_sample_html()))
        async with httpx.AsyncClient() as client:
            adapter = MatPoolAdapter(client, clock=lambda: NOW)
            page_all = await adapter.fetch_offers(default_matpool_query("all"))
            page_17 = await adapter.fetch_offers(default_matpool_query("17区"))

    assert page_all.next_page is None
    assert len(page_all.offers) == 3
    assert len(page_17.offers) == 1
    assert page_17.offers[0].gpu_model_norm == "RTX 4090"


@pytest.mark.asyncio
async def test_adapter_429_preserves_retry_after() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(MATPOOL_MARKET_URL).mock(
            return_value=httpx.Response(429, headers={"Retry-After": "45"})
        )
        async with httpx.AsyncClient() as client:
            adapter = MatPoolAdapter(client, clock=lambda: NOW)
            with pytest.raises(AdapterError) as caught:
                await adapter.fetch_offers(default_matpool_query())

    assert caught.value.status_code == 429
    assert caught.value.retry_after_seconds == 45


@pytest.mark.asyncio
async def test_adapter_transport_and_schema_failures_never_return_empty_page() -> None:
    with respx.mock(assert_all_called=True) as mock:
        mock.get(MATPOOL_MARKET_URL).mock(side_effect=httpx.ReadTimeout("timeout"))
        async with httpx.AsyncClient() as client:
            adapter = MatPoolAdapter(client, clock=lambda: NOW)
            with pytest.raises(AdapterError) as caught:
                await adapter.fetch_offers(default_matpool_query())
    assert caught.value.status_code is None

    with respx.mock(assert_all_called=True) as mock:
        mock.get(MATPOOL_MARKET_URL).mock(
            return_value=httpx.Response(200, text="<html><body>empty</body></html>")
        )
        async with httpx.AsyncClient() as client:
            adapter = MatPoolAdapter(client, clock=lambda: NOW)
            with pytest.raises(AdapterError) as caught:
                await adapter.fetch_offers(default_matpool_query())
    assert caught.value.status_code == 200


def test_price_mismatch_between_offer_and_sku_raises_schema_error() -> None:
    sku_mismatch = _b64_sku(
        {
            "gpu_model": "NVIDIA A30",
            "domain": 0,
            "driver_version": "580",
            "price_millicent": 999000,
            "gpu_ram_mb": 24576,
        }
    )
    doc = {
        "@type": "ItemList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "item": {
                    "@type": "Product",
                    "name": "A30 1区 GPU 云服务器",
                    "description": "显存 24GB，按小时计费",
                    "sku": sku_mismatch,
                    "offers": {
                        "@type": "Offer",
                        "price": 2.19,
                        "priceCurrency": "CNY",
                        "availability": "https://schema.org/InStock",
                    },
                },
            }
        ],
    }
    html = f'<script type="application/ld+json">{json.dumps(doc)}</script>'
    with pytest.raises(AdapterError):
        parse_matpool_html(html, fetched_at=NOW)


def test_unknown_availability_falls_back_to_reference_section() -> None:
    doc = {
        "@type": "ItemList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "item": {
                    "@type": "Product",
                    "name": "A16 1区 GPU 云服务器",
                    "description": "显存 15GB，按小时计费",
                    "offers": {
                        "@type": "Offer",
                        "price": 0.55,
                        "priceCurrency": "CNY",
                        "availability": "https://schema.org/PreOrder",
                    },
                },
            }
        ],
    }
    html = f'<script type="application/ld+json">{json.dumps(doc)}</script>'
    offers = parse_matpool_html(html, fetched_at=NOW)
    assert offers[0].availability == Availability.UNKNOWN
    assert evaluate_evidence(offers[0], now=NOW).section == "参考区"


@pytest.mark.asyncio
async def test_reject_wrong_product_or_unexpected_page() -> None:
    async with httpx.AsyncClient() as client:
        adapter = MatPoolAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError):
            await adapter.fetch_offers(
                OfferQuery(
                    product="other",
                    credential_scope="public",
                    region="all",
                    endpoint="/host-market/gpu",
                )
            )
        with pytest.raises(AdapterError):
            await adapter.fetch_offers(
                OfferQuery(
                    product="matpool_gpu",
                    credential_scope="public",
                    region="all",
                    endpoint="/host-market/gpu",
                    page="2",
                )
            )


@pytest.mark.asyncio
async def test_market_redirect_limits_and_retry_date(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []
    mode = "external"

    def respond(req: httpx.Request) -> httpx.Response:
        requests.append(str(req.url))
        if mode == "retry":
            return httpx.Response(429, headers={"Retry-After": "Wed, 23 Dec 2026 10:00:31 GMT"})
        if mode == "body":
            return httpx.Response(200, text=_sample_html())
        location = MATPOOL_MARKET_URL if mode == "loop" else "https://example.invalid/market"
        return httpx.Response(302, headers={"Location": location})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        adapter = MatPoolAdapter(client, clock=lambda: NOW)
        for mode, expected in (("external", 1), ("loop", 4), ("retry", 1), ("body", 1)):
            requests.clear()
            monkeypatch.setattr("gpu_radar.adapters.matpool.MAX_PAGE_BYTES", 512)
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_matpool_query())
            assert requests == [MATPOOL_MARKET_URL] * expected
            if mode == "retry":
                assert exc.value.retry_after_seconds == 31


def test_market_integrity_and_unknown_basis(monkeypatch: pytest.MonkeyPatch) -> None:
    html = _sample_html()
    for invalid in (
        html + html,
        html.replace('"numberOfItems": 3', '"numberOfItems": 4'),
        html.replace(MATPOOL_MARKET_URL, "https://example.invalid/"),
        '<script type="application/ld+json">{</script>' + html,
    ):
        with pytest.raises(AdapterError):
            parse_matpool_html(invalid, fetched_at=NOW)
    for name in ("MAX_OFFERS", "MAX_SKU", "MAX_BLOCKS"):
        with monkeypatch.context() as scoped:
            scoped.setattr("gpu_radar.adapters.matpool." + name, 0)
            with pytest.raises(AdapterError):
                parse_matpool_html(html, fetched_at=NOW)
    for partial in (
        html.replace('"priceCurrency": "CNY",', ""),
        html.replace("https://schema.org/InStock", "https://example.invalid/InStock"),
        html.replace('"sku":', '"unused":').replace("按小时计费", ""),
    ):
        offer = parse_matpool_html(partial, fetched_at=NOW)[0]
        assert not evaluate_evidence(offer, now=NOW).is_live

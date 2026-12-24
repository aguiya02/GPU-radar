from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import respx

from gpu_radar.adapters.aigalaxy import (
    AIGALAXY_OPTIONS_URL,
    AIGALAXY_PRICEINFO_URL,
    AIGALAXY_SELECTOR_URL,
    AigalaxyAdapter,
    default_aigalaxy_query,
    normalize_aigalaxy_gpu,
    parse_aigalaxy_districts,
    parse_aigalaxy_offers,
)
from gpu_radar.adapters.base import AdapterError, OfferQuery
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import AccessMode, Availability, PriceBasis, PriceLevel, StockLevel
from gpu_radar.core.pricing import calculate_task_cost

NOW = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)

SAMPLE_OPTIONS: dict[str, object] = {
    "status": 0,
    "reason": "success",
    "data": {
        "district_selector": [
            {"label": "上海", "value": "js"},
            {"label": "可用区4", "value": "js4"},
        ]
    },
}

SAMPLE_SELECTOR: dict[str, object] = {
    "status": 0,
    "reason": "success",
    "data": {
        "all_districts": ["js"],
        "all_gputypes": ["CPU", "GeForce RTX 4090", "NVIDIA A100-SXM4-40GB"],
        "gpu_resource_map": {
            "CPU": {"ValidDistricts": ["js"], "ValidCards": {"1": 5}, "ValidHosts": ["h0"]},
            "GeForce RTX 4090": {
                "ValidDistricts": ["js"],
                "ValidCards": {"1": 0, "2": 0},
                "ValidHosts": ["h1", "h2"],
            },
            "NVIDIA A100-SXM4-40GB": {
                "ValidDistricts": ["js"],
                "ValidCards": {"1": 3, "2": 1, "4": 0},
                "ValidHosts": ["h3", "h4"],
            },
        },
    },
}

SAMPLE_PRICEINFO: dict[str, object] = {
    "status": 0,
    "reason": "success",
    "data": {
        "gpuConfigsMap": {
            "GeForce RTX 4090": {"GpuMemory": 24, "KvmPriceHour": Decimal("1.65")},
            "NVIDIA A100-SXM4-40GB": {"GpuMemory": 40, "KvmPriceHour": Decimal("2.75")},
        },
        "price": {},
        "gpuMemMap": {},
    },
}


def test_parse_aigalaxy_uses_valid_cards_not_valid_hosts() -> None:
    districts = parse_aigalaxy_districts(SAMPLE_OPTIONS)
    offers = parse_aigalaxy_offers(
        SAMPLE_SELECTOR, SAMPLE_PRICEINFO, districts=districts, fetched_at=NOW
    )
    # CPU skipped; 4090 has 1-card unavailable despite 2 ValidHosts; A100 has 1-card & 2-card live.
    assert len(offers) == 3
    rtx4090, a100_1, a100_2 = offers

    assert rtx4090.provider == "aigalaxy"
    assert rtx4090.region == "上海"
    assert rtx4090.gpu_model_norm == "RTX 4090"
    assert rtx4090.availability == Availability.UNAVAILABLE
    assert rtx4090.available_count == 0
    assert not evaluate_evidence(rtx4090, now=NOW).is_live

    assert a100_1.gpu_model_norm == "A100-SXM4-40GB"
    assert a100_1.vram_gb == 40
    assert a100_1.gpu_count == 1
    assert a100_1.access_mode == AccessMode.PUBLIC
    assert a100_1.stock_level == StockLevel.S3
    assert a100_1.price_level == PriceLevel.P2
    assert a100_1.availability == Availability.AVAILABLE
    assert a100_1.available_count == 3
    assert a100_1.count_unit == "configuration"
    assert a100_1.same_host is True
    assert a100_1.price_basis == PriceBasis.PER_GPU
    assert a100_1.raw_price == Decimal("2.75")
    assert evaluate_evidence(a100_1, now=NOW).is_live
    assert calculate_task_cost(a100_1, 120).effective_task_cost == Decimal("5.50")

    assert a100_2.gpu_count == 2
    assert a100_2.available_count == 1
    assert a100_2.total_cny_per_hour == Decimal("5.50")
    assert evaluate_evidence(a100_2, now=NOW).is_live
    assert calculate_task_cost(a100_2, 120).effective_task_cost == Decimal("11.00")


def test_normalize_aigalaxy_gpu_keeps_variants() -> None:
    assert normalize_aigalaxy_gpu("GeForce RTX 4090PLUS") == "RTX 4090PLUS"
    assert normalize_aigalaxy_gpu("Tesla V100-32GB") == "V100-32GB"
    assert normalize_aigalaxy_gpu("NVIDIA A30") == "A30"


@pytest.mark.asyncio
@respx.mock
async def test_aigalaxy_adapter_caches_options_and_handles_errors() -> None:
    now = [NOW]
    opts_route = respx.post(AIGALAXY_OPTIONS_URL).mock(
        return_value=httpx.Response(200, json=SAMPLE_OPTIONS)
    )
    sel_route = respx.post(AIGALAXY_SELECTOR_URL).mock(
        return_value=httpx.Response(200, json=SAMPLE_SELECTOR)
    )
    price_route = respx.post(AIGALAXY_PRICEINFO_URL).mock(
        return_value=httpx.Response(
            200,
            text='{"status":0,"data":{"gpuConfigsMap":{'
            '"GeForce RTX 4090":{"GpuMemory":24,"KvmPriceHour":1.65},'
            '"NVIDIA A100-SXM4-40GB":{"GpuMemory":40,"KvmPriceHour":2.75}'
            '},"price":{},"gpuMemMap":{}}}',
        )
    )

    async with httpx.AsyncClient() as client:
        adapter = AigalaxyAdapter(client, options_cache_ttl_seconds=60, clock=lambda: now[0])
        page = await adapter.fetch_offers(default_aigalaxy_query())
        assert len(page.offers) == 3
        assert opts_route.call_count == 1
        assert sel_route.call_count == 1
        assert price_route.call_count == 1

        now[0] += timedelta(seconds=30)
        filtered = await adapter.fetch_offers(default_aigalaxy_query(region="上海"))
        assert len(filtered.offers) == 3
        assert opts_route.call_count == 1

        now[0] += timedelta(seconds=61)
        await adapter.fetch_offers(default_aigalaxy_query())
        assert opts_route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_aigalaxy_rejects_redirect_and_bad_precision() -> None:
    respx.post(AIGALAXY_OPTIONS_URL).mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example/x"})
    )
    async with httpx.AsyncClient() as client:
        adapter = AigalaxyAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_aigalaxy_query())
        assert exc.value.status_code == 200

    bad_price: dict[str, object] = {
        "status": 0,
        "data": {
            "gpuConfigsMap": {
                "GeForce RTX 4090": {"GpuMemory": 24, "KvmPriceHour": Decimal("0.0000001")},
                "NVIDIA A100-SXM4-40GB": {"GpuMemory": 40, "KvmPriceHour": Decimal("2.75")},
            },
            "price": {},
            "gpuMemMap": {},
        },
    }
    with pytest.raises(AdapterError) as exc:
        parse_aigalaxy_offers(SAMPLE_SELECTOR, bad_price, districts={"js": "上海"}, fetched_at=NOW)
    assert exc.value.status_code == 200


@pytest.mark.asyncio
async def test_aigalaxy_rejects_invalid_query() -> None:
    async with httpx.AsyncClient() as client:
        adapter = AigalaxyAdapter(client, clock=lambda: NOW)
        for bad_query in (
            OfferQuery(
                product="other",
                credential_scope="public",
                region="all",
                endpoint="/api/store/get_kvm_gpu_selector",
            ),
            OfferQuery(
                product="aigalaxy_gpu",
                credential_scope="acct-1",
                region="all",
                endpoint="/api/store/get_kvm_gpu_selector",
            ),
            OfferQuery(
                product="aigalaxy_gpu",
                credential_scope="public",
                region="all",
                endpoint="/api/store/get_kvm_gpu_selector",
                page="2",
            ),
        ):
            with pytest.raises(AdapterError):
                await adapter.fetch_offers(bad_query)

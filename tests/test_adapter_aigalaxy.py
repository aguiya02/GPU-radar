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
    # CPU skipped; explicit 0 tiers (4090 2-card, A100 4-card) kept for out-of-stock history.
    assert len(offers) == 5
    rtx4090_1, rtx4090_2, a100_1, a100_2, a100_4 = offers

    assert rtx4090_1.provider == "aigalaxy"
    assert rtx4090_1.region == "上海"
    assert rtx4090_1.gpu_model_norm == "RTX 4090"
    assert rtx4090_1.availability == Availability.UNAVAILABLE
    assert rtx4090_1.available_count == 0
    assert not evaluate_evidence(rtx4090_1, now=NOW).is_live
    assert rtx4090_2.gpu_count == 2 and rtx4090_2.availability == Availability.UNAVAILABLE
    assert a100_4.gpu_count == 4 and a100_4.availability == Availability.UNAVAILABLE
    assert a100_4.available_count == 0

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
        assert len(page.offers) == 5
        assert opts_route.call_count == 1
        assert sel_route.call_count == 1
        assert price_route.call_count == 1

        now[0] += timedelta(seconds=30)
        filtered = await adapter.fetch_offers(default_aigalaxy_query(region="上海"))
        assert len(filtered.offers) == 5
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


def test_p1_05_conflicting_districts_or_empty_hosts_blocked_and_missing_key_unknown() -> None:
    # Case 1: 2-card positive while ValidDistricts and ValidHosts are both empty; "1" key absent.
    selector_conflict: dict[str, object] = {
        "status": 0,
        "data": {
            "all_districts": ["d1", "d2"],
            "all_gputypes": ["NVIDIA A100"],
            "gpu_resource_map": {
                "NVIDIA A100": {
                    "ValidDistricts": [],
                    "ValidCards": {"2": 1},
                    "ValidHosts": [],
                }
            },
        },
    }
    priceinfo: dict[str, object] = {
        "status": 0,
        "data": {
            "gpuConfigsMap": {"NVIDIA A100": {"GpuMemory": 40, "KvmPriceHour": Decimal("2.75")}}
        },
    }
    offers = parse_aigalaxy_offers(
        selector_conflict, priceinfo, districts={"d1": "华东", "d2": "华北"}, fetched_at=NOW
    )
    assert len(offers) == 2
    one_card, two_card = offers
    # Absent "1" key is UNKNOWN (distinct from explicit 0)
    assert one_card.gpu_count == 1
    assert one_card.availability == Availability.UNKNOWN
    assert one_card.available_count is None
    assert not evaluate_evidence(one_card, now=NOW).is_live

    # 2-card conflict must NOT borrow d1/d2 or pass live evidence
    assert two_card.gpu_count == 2
    assert "华东" not in two_card.region and "华北" not in two_card.region
    assert two_card.stock_level == StockLevel.S1
    assert two_card.same_host is None
    assert not evaluate_evidence(two_card, now=NOW).is_live

    # Case 2: ValidDistricts present, ValidHosts explicitly empty on 2-card -> same_host unconfirmed
    selector_empty_hosts: dict[str, object] = {
        "status": 0,
        "data": {
            "all_gputypes": ["NVIDIA A100"],
            "gpu_resource_map": {
                "NVIDIA A100": {
                    "ValidDistricts": ["d1"],
                    "ValidCards": {"1": 2, "2": 1},
                    "ValidHosts": [],
                }
            },
        },
    }
    h_offers = parse_aigalaxy_offers(
        selector_empty_hosts, priceinfo, districts={"d1": "华东"}, fetched_at=NOW
    )
    assert evaluate_evidence(h_offers[0], now=NOW).is_live
    assert h_offers[1].gpu_count == 2 and h_offers[1].same_host is None
    ev2 = evaluate_evidence(h_offers[1], now=NOW)
    assert not ev2.is_live and "same_host" in ev2.reasons


def test_p1_06_aigalaxy_config_hash_tracks_vram_and_survives_district_changes() -> None:
    def _sel(dists: list[str]) -> dict[str, object]:
        return {
            "status": 0,
            "data": {
                "all_gputypes": ["NVIDIA A100"],
                "gpu_resource_map": {
                    "NVIDIA A100": {
                        "ValidDistricts": dists,
                        "ValidCards": {"1": 2},
                        "ValidHosts": ["h1"],
                    }
                },
            },
        }

    def _price(vram: int) -> dict[str, object]:
        return {
            "status": 0,
            "data": {
                "gpuConfigsMap": {
                    "NVIDIA A100": {"GpuMemory": vram, "KvmPriceHour": Decimal("2.75")}
                }
            },
        }

    o_40_d1 = parse_aigalaxy_offers(
        _sel(["js"]), _price(40), districts={"js": "上海", "js4": "可用区4"}, fetched_at=NOW
    )[0]
    o_40_d12 = parse_aigalaxy_offers(
        _sel(["js", "js4"]), _price(40), districts={"js": "上海", "js4": "可用区4"}, fetched_at=NOW
    )[0]
    o_80_d1 = parse_aigalaxy_offers(
        _sel(["js"]), _price(80), districts={"js": "上海", "js4": "可用区4"}, fetched_at=NOW
    )[0]

    assert o_40_d1.config_hash.startswith("aigalaxy-kvm-v2:")
    # District set fluctuation keeps history key continuous
    assert o_40_d1.config_hash == o_40_d12.config_hash
    assert o_40_d12.region == "上海/可用区4"
    # VRAM change creates a distinct history key
    assert o_40_d1.config_hash != o_80_d1.config_hash


@pytest.mark.asyncio
async def test_p1_08_aigalaxy_strips_cookies_per_hop_without_clearing_shared_jar() -> None:
    seen_public_headers: list[dict[str, str]] = []
    sel_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sel_hits
        url = str(request.url)
        if url == "https://private.example/ping":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "priv=keep; Path=/"},
                json={"cookie": request.headers.get("cookie", "")},
            )
        seen_public_headers.append({k.lower(): v for k, v in request.headers.items()})
        if url == AIGALAXY_OPTIONS_URL:
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=opt; Path=/"},
                json=SAMPLE_OPTIONS,
            )
        if url == AIGALAXY_SELECTOR_URL:
            sel_hits += 1
            if sel_hits == 1:
                return httpx.Response(
                    307,
                    headers={
                        "Location": AIGALAXY_SELECTOR_URL,
                        "Set-Cookie": "sid=redir; Path=/",
                    },
                )
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=sel; Path=/"},
                json=SAMPLE_SELECTOR,
            )
        return httpx.Response(
            200,
            headers={"Set-Cookie": "sid=price; Path=/"},
            text='{"status":0,"data":{"gpuConfigsMap":{'
            '"GeForce RTX 4090":{"GpuMemory":24,"KvmPriceHour":1.65},'
            '"NVIDIA A100-SXM4-40GB":{"GpuMemory":40,"KvmPriceHour":2.75}'
            '},"price":{},"gpuMemMap":{}}}',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await client.get("https://private.example/ping")
        adapter = AigalaxyAdapter(client, clock=lambda: NOW)
        await adapter.fetch_offers(default_aigalaxy_query())
        await adapter.fetch_offers(default_aigalaxy_query())
        priv_resp = await client.get("https://private.example/ping")
        assert "priv=keep" in priv_resp.json()["cookie"]

    assert len(seen_public_headers) == 6
    for hdrs in seen_public_headers:
        assert "cookie" not in hdrs and "authorization" not in hdrs


@pytest.mark.asyncio
async def test_p1_10_aigalaxy_enforces_depth_label_and_expansion_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deep_json = "{" + '"a":' * 35 + "1" + "}" * 35

    def deep_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AIGALAXY_OPTIONS_URL:
            return httpx.Response(200, json=SAMPLE_OPTIONS)
        return httpx.Response(200, text=deep_json)

    async with httpx.AsyncClient(transport=httpx.MockTransport(deep_handler)) as client:
        adapter = AigalaxyAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_aigalaxy_query())
        assert exc.value.status_code == 200

    import gpu_radar.adapters.aigalaxy as aigalaxy_mod

    districts = parse_aigalaxy_districts(SAMPLE_OPTIONS)
    # Exact offer boundary passes; +1 fails whole snapshot
    monkeypatch.setattr(aigalaxy_mod, "MAX_OFFERS", 5)
    assert (
        len(
            parse_aigalaxy_offers(
                SAMPLE_SELECTOR, SAMPLE_PRICEINFO, districts=districts, fetched_at=NOW
            )
        )
        == 5
    )
    monkeypatch.setattr(aigalaxy_mod, "MAX_OFFERS", 4)
    with pytest.raises(AdapterError):
        parse_aigalaxy_offers(
            SAMPLE_SELECTOR, SAMPLE_PRICEINFO, districts=districts, fetched_at=NOW
        )


@pytest.mark.asyncio
async def test_p2_12_aigalaxy_tracks_stock_and_price_timestamps_independently() -> None:
    current = [NOW]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == AIGALAXY_OPTIONS_URL:
            return httpx.Response(200, json=SAMPLE_OPTIONS)
        if url == AIGALAXY_SELECTOR_URL:
            # Selector finishes at T0 + 1s; stock clock must capture this moment.
            current[0] = NOW + timedelta(seconds=1)
            return httpx.Response(200, json=SAMPLE_SELECTOR)
        # Price endpoint is slow (+120s after stock response); must NOT renew stock TTL.
        current[0] = NOW + timedelta(seconds=121)
        return httpx.Response(
            200,
            text='{"status":0,"data":{"gpuConfigsMap":{'
            '"GeForce RTX 4090":{"GpuMemory":24,"KvmPriceHour":1.65},'
            '"NVIDIA A100-SXM4-40GB":{"GpuMemory":40,"KvmPriceHour":2.75}'
            '},"price":{},"gpuMemMap":{}}}',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = AigalaxyAdapter(client, ttl_seconds=180, clock=lambda: current[0])
        page = await adapter.fetch_offers(default_aigalaxy_query())

    live_offer = next(
        o for o in page.offers if o.availability == Availability.AVAILABLE and o.gpu_count == 1
    )
    expected_stock_at = NOW + timedelta(seconds=1)
    expected_price_at = NOW + timedelta(seconds=121)
    assert live_offer.fetched_at == expected_stock_at
    assert live_offer.stock_expires_at == expected_stock_at + timedelta(seconds=180)
    assert live_offer.price_expires_at == expected_price_at + timedelta(seconds=180)
    assert live_offer.expires_at == expected_stock_at + timedelta(seconds=180)

    # Still live right when fetch completes, but expires at stock_expires_at (NOT price_expires_at).
    assert evaluate_evidence(live_offer, now=expected_price_at).is_live
    expired = evaluate_evidence(live_offer, now=expected_stock_at + timedelta(seconds=180))
    assert not expired.is_live
    assert "stock_expired_or_unknown" in expired.reasons
    assert "snapshot_expired" in expired.reasons
    assert "price_expired_or_unknown" not in expired.reasons

    # When price response lags beyond stock TTL, offer is immediately expired upon arrival.
    stale_offers = parse_aigalaxy_offers(
        SAMPLE_SELECTOR,
        SAMPLE_PRICEINFO,
        districts=parse_aigalaxy_districts(SAMPLE_OPTIONS),
        fetched_at=NOW,
        stock_fetched_at=NOW,
        price_fetched_at=NOW + timedelta(seconds=200),
        ttl_seconds=180,
    )
    stale_live = next(
        o for o in stale_offers if o.availability == Availability.AVAILABLE and o.gpu_count == 1
    )
    assert stale_live.expires_at == NOW + timedelta(seconds=180)
    assert not evaluate_evidence(stale_live, now=NOW + timedelta(seconds=200)).is_live

    # Separate stock/price TTLs: overall expires_at always picks the earlier expiry.
    split_offers = parse_aigalaxy_offers(
        SAMPLE_SELECTOR,
        SAMPLE_PRICEINFO,
        districts=parse_aigalaxy_districts(SAMPLE_OPTIONS),
        fetched_at=NOW,
        stock_fetched_at=NOW,
        price_fetched_at=NOW + timedelta(seconds=10),
        stock_ttl_seconds=180,
        price_ttl_seconds=60,
    )
    split_live = next(
        o for o in split_offers if o.availability == Availability.AVAILABLE and o.gpu_count == 1
    )
    assert split_live.stock_expires_at == NOW + timedelta(seconds=180)
    assert split_live.price_expires_at == NOW + timedelta(seconds=70)
    assert split_live.expires_at == NOW + timedelta(seconds=70)

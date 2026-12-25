from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import respx

from gpu_radar.adapters.base import AdapterError, OfferQuery
from gpu_radar.adapters.xiangongyun import (
    XIANGONGYUN_CONSOLE_URL,
    XIANGONGYUN_LIST_URL,
    XiangongyunAdapter,
    default_xiangongyun_query,
    normalize_xiangongyun_gpu,
    parse_xiangongyun_machines,
)
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import AccessMode, Availability, PriceBasis, PriceLevel, StockLevel
from gpu_radar.core.pricing import calculate_task_cost

NOW = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)

SAMPLE_RESPONSE: dict[str, object] = {
    "code": 200,
    "data": [
        {
            "name": "RTX 4090 D",
            "gpu_model": "NVIDIA GeForce RTX 4090 D",
            "gpu_memory": 24,
            "cpu_core": 14,
            "memory": 120,
            "system_disk": 100,
            "data_disk": 100,
            "price_per_hour": 199000000,
            "min": 1,
            "max": 4,
            "data_center": [{"id": 1, "name": "浙江一区", "min": 1}],
        },
        {
            "name": "RTX 4090 D 48G",
            "gpu_model": "NVIDIA GeForce RTX 4090 D 48G",
            "gpu_memory": 48,
            "cpu_core": 14,
            "memory": 120,
            "system_disk": 100,
            "data_disk": 100,
            "price_per_hour": 329000000,
            "min": 1,
            "max": 0,
            "data_center": [{"id": 1, "name": "浙江一区", "min": 1}],
        },
        {
            "name": "RTX 4090",
            "gpu_model": "NVIDIA GeForce RTX 4090",
            "gpu_memory": 24,
            "cpu_core": 14,
            "memory": 120,
            "system_disk": 100,
            "data_disk": 100,
            "price_per_hour": 239000000,
            "min": 1,
            "max": 2,
            "data_center": [],
        },
    ],
}


def test_parse_xiangongyun_enforces_max_and_dc_availability() -> None:
    offers = parse_xiangongyun_machines(SAMPLE_RESPONSE, fetched_at=NOW)
    assert len(offers) == 3

    in_stock, sold_max0, sold_empty_dc = offers

    assert in_stock.provider == "xiangongyun"
    assert in_stock.region == "浙江一区"
    assert in_stock.gpu_model_norm == "RTX 4090D"
    assert in_stock.vram_gb == 24
    assert in_stock.cpu == "14C"
    assert in_stock.ram_gb == 120
    assert in_stock.disk_gb == 200
    assert in_stock.access_mode == AccessMode.PUBLIC
    assert in_stock.stock_level == StockLevel.S2
    assert in_stock.price_level == PriceLevel.P2
    assert in_stock.availability == Availability.AVAILABLE
    assert in_stock.available_count is None
    assert in_stock.price_basis == PriceBasis.PER_GPU
    assert in_stock.raw_price == Decimal("1.99")
    assert in_stock.deep_link == XIANGONGYUN_CONSOLE_URL
    assert evaluate_evidence(in_stock, now=NOW).is_live
    assert calculate_task_cost(in_stock, 120).effective_task_cost == Decimal("3.98")

    # max == 0 MUST be treated as unavailable even when data_center is non-empty
    assert sold_max0.gpu_model_norm == "RTX 4090D 48G"
    assert sold_max0.availability == Availability.UNAVAILABLE
    assert not evaluate_evidence(sold_max0, now=NOW).is_live

    # empty data_center with max > 0 MUST NOT be live (datacenter unknown, distinct from max==0)
    assert sold_empty_dc.availability == Availability.UNKNOWN
    assert sold_empty_dc.stock_level == StockLevel.S1
    assert not evaluate_evidence(sold_empty_dc, now=NOW).is_live


def test_normalize_xiangongyun_gpu() -> None:
    assert normalize_xiangongyun_gpu("RTX 4090 D") == "RTX 4090D"
    assert normalize_xiangongyun_gpu("NVIDIA GeForce RTX 4090 D 48G") == "RTX 4090D 48G"
    assert normalize_xiangongyun_gpu("RTX 4090") == "RTX 4090"


@pytest.mark.asyncio
@respx.mock
async def test_xiangongyun_adapter_fetches_filters_and_handles_429() -> None:
    route = respx.post(XIANGONGYUN_LIST_URL).mock(
        return_value=httpx.Response(200, json=SAMPLE_RESPONSE)
    )
    async with httpx.AsyncClient() as client:
        adapter = XiangongyunAdapter(client, clock=lambda: NOW)
        page = await adapter.fetch_offers(default_xiangongyun_query())
        assert len(page.offers) == 3
        assert route.call_count == 1

        filtered = await adapter.fetch_offers(default_xiangongyun_query(region="浙江一区"))
        assert len(filtered.offers) == 2

    respx.reset()
    respx.post(XIANGONGYUN_LIST_URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "30"})
    )
    async with httpx.AsyncClient() as client:
        adapter = XiangongyunAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_xiangongyun_query())
        assert exc.value.status_code == 429
        assert exc.value.retry_after_seconds == 30


@pytest.mark.asyncio
@respx.mock
async def test_xiangongyun_rejects_redirect_corrupt_price_and_bad_query() -> None:
    respx.post(XIANGONGYUN_LIST_URL).mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example/api"})
    )
    async with httpx.AsyncClient() as client:
        adapter = XiangongyunAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_xiangongyun_query())
        assert exc.value.status_code == 200

    # Price 1e-8 = 1 is unrepresentable in 1e-6 micro-yuan precision -> schema error
    bad_payload: dict[str, object] = {
        "code": 200,
        "data": [
            {
                "name": "RTX 4090",
                "gpu_model": "RTX 4090",
                "gpu_memory": 24,
                "price_per_hour": 1,
                "max": 1,
                "data_center": [{"id": 1, "name": "浙江一区"}],
            }
        ],
    }
    with pytest.raises(AdapterError) as exc:
        parse_xiangongyun_machines(bad_payload, fetched_at=NOW)
    assert exc.value.status_code == 200

    async with httpx.AsyncClient() as client:
        adapter = XiangongyunAdapter(client, clock=lambda: NOW)
        for bad_query in (
            OfferQuery(
                product="other",
                credential_scope="public",
                region="all",
                endpoint="/api/machine/list",
            ),
            OfferQuery(
                product="xiangongyun_gpu",
                credential_scope="private",
                region="all",
                endpoint="/api/machine/list",
            ),
            OfferQuery(
                product="xiangongyun_gpu",
                credential_scope="public",
                region="all",
                endpoint="/api/machine/list",
                page="2",
            ),
        ):
            with pytest.raises(AdapterError):
                await adapter.fetch_offers(bad_query)


def test_p1_07_min_cards_and_zero_price_separated_from_stock() -> None:
    payload: dict[str, object] = {
        "code": 200,
        "data": [
            # Top-level min=2 -> single-card unconfirmed/downgraded
            {
                "name": "RTX 4090",
                "gpu_model": "RTX 4090",
                "gpu_memory": 24,
                "price_per_hour": 199000000,
                "min": 2,
                "max": 4,
                "data_center": [{"id": 1, "name": "浙江一区", "min": 2}],
            },
            # Missing min when max=4 -> single-card unconfirmed/downgraded
            {
                "name": "RTX 4090",
                "gpu_model": "RTX 4090",
                "gpu_memory": 24,
                "price_per_hour": 199000000,
                "max": 4,
                "data_center": [{"id": 2, "name": "北京一区"}],
            },
            # Mixed DC min limits under top-level min=1
            {
                "name": "RTX 4090",
                "gpu_model": "RTX 4090",
                "gpu_memory": 24,
                "price_per_hour": 199000000,
                "min": 1,
                "max": 4,
                "data_center": [
                    {"id": 3, "name": "可单卡区", "min": 1},
                    {"id": 4, "name": "仅多卡区", "min": 2},
                ],
            },
            # Zero price with max=4, min=1 -> AVAILABLE stock with unknown price (not UNAVAILABLE!)
            {
                "name": "RTX 4090",
                "gpu_model": "RTX 4090",
                "gpu_memory": 24,
                "price_per_hour": 0,
                "min": 1,
                "max": 4,
                "data_center": [{"id": 5, "name": "零价有货区", "min": 1}],
            },
        ],
    }
    offers = parse_xiangongyun_machines(payload, fetched_at=NOW)
    assert len(offers) == 5
    min2, missing_min_max4, dc_min1, dc_min2, zero_price = offers

    assert not evaluate_evidence(min2, now=NOW).is_live
    assert min2.stock_level == StockLevel.S1 and min2.availability == Availability.UNKNOWN

    assert not evaluate_evidence(missing_min_max4, now=NOW).is_live
    assert missing_min_max4.stock_level == StockLevel.S1

    assert evaluate_evidence(dc_min1, now=NOW).is_live
    assert not evaluate_evidence(dc_min2, now=NOW).is_live
    assert dc_min2.stock_level == StockLevel.S1

    assert zero_price.availability == Availability.AVAILABLE
    assert zero_price.stock_level == StockLevel.S2
    assert zero_price.raw_price is None
    assert zero_price.price_level == PriceLevel.P0
    ev_zero = evaluate_evidence(zero_price, now=NOW)
    assert not ev_zero.is_live and "price" in ev_zero.reasons


def test_p1_06_xiangongyun_empty_dc_global_vs_unknown_and_restock_continuity() -> None:
    def _payload(max_cards: int, dcs: list[dict[str, object]]) -> dict[str, object]:
        return {
            "code": 200,
            "data": [
                {
                    "name": "RTX 4090 D",
                    "gpu_model": "NVIDIA GeForce RTX 4090 D",
                    "gpu_memory": 24,
                    "cpu_core": 14,
                    "memory": 120,
                    "system_disk": 100,
                    "data_disk": 100,
                    "price_per_hour": 199000000,
                    "min": 1,
                    "max": max_cards,
                    "data_center": dcs,
                }
            ],
        }

    before = parse_xiangongyun_machines(
        _payload(4, [{"id": 1, "name": "浙江一区", "min": 1}]), fetched_at=NOW
    )[0]
    global_out = parse_xiangongyun_machines(_payload(0, []), fetched_at=NOW)[0]
    unknown_dc = parse_xiangongyun_machines(_payload(2, []), fetched_at=NOW)[0]
    restocked = parse_xiangongyun_machines(
        _payload(4, [{"id": 1, "name": "浙江一区(更名)", "min": 1}]), fetched_at=NOW
    )[0]

    assert before.config_hash.startswith("xiangongyun-v2:")
    assert global_out.availability == Availability.UNAVAILABLE and global_out.zone == "global"
    assert (
        unknown_dc.availability == Availability.UNKNOWN and unknown_dc.stock_level == StockLevel.S1
    )
    assert global_out.config_hash != before.config_hash
    assert unknown_dc.config_hash != global_out.config_hash
    # Restocking same dc_id resumes the exact per-DC history key
    assert restocked.config_hash == before.config_hash


@pytest.mark.asyncio
async def test_p1_08_xiangongyun_strips_cookies_per_hop_without_clearing_shared_jar() -> None:
    seen_public_headers: list[dict[str, str]] = []
    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        url = str(request.url)
        if url == "https://private.example/ping":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "priv=keep; Path=/"},
                json={"cookie": request.headers.get("cookie", "")},
            )
        seen_public_headers.append({k.lower(): v for k, v in request.headers.items()})
        hits += 1
        if hits == 1:
            return httpx.Response(
                307,
                headers={
                    "Location": XIANGONGYUN_LIST_URL,
                    "Set-Cookie": "sid=redir; Path=/",
                },
            )
        return httpx.Response(
            200,
            headers={"Set-Cookie": "sid=list; Path=/"},
            json=SAMPLE_RESPONSE,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await client.get("https://private.example/ping")
        adapter = XiangongyunAdapter(client, clock=lambda: NOW)
        await adapter.fetch_offers(default_xiangongyun_query())
        await adapter.fetch_offers(default_xiangongyun_query())
        priv_resp = await client.get("https://private.example/ping")
        assert "priv=keep" in priv_resp.json()["cookie"]

    assert len(seen_public_headers) == 3
    for hdrs in seen_public_headers:
        assert "cookie" not in hdrs and "authorization" not in hdrs


@pytest.mark.asyncio
async def test_p1_10_xiangongyun_enforces_depth_label_and_expansion_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deep_json = "[" * 40 + "]" * 40

    def deep_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=deep_json)

    async with httpx.AsyncClient(transport=httpx.MockTransport(deep_handler)) as client:
        adapter = XiangongyunAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_xiangongyun_query())
        assert exc.value.status_code == 200

    import gpu_radar.adapters.xiangongyun as xgy_mod

    monkeypatch.setattr(xgy_mod, "MAX_OFFERS", 3)
    assert len(parse_xiangongyun_machines(SAMPLE_RESPONSE, fetched_at=NOW)) == 3
    monkeypatch.setattr(xgy_mod, "MAX_OFFERS", 2)
    with pytest.raises(AdapterError):
        parse_xiangongyun_machines(SAMPLE_RESPONSE, fetched_at=NOW)

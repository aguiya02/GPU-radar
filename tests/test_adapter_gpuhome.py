from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import respx

from gpu_radar.adapters.base import AdapterError, OfferQuery
from gpu_radar.adapters.gpuhome import (
    GPUHOME_DATACENTERS_URL,
    GPUHOME_MARKET_URL,
    GPUHOME_PRODUCTS_URL,
    GpuhomeAdapter,
    default_gpuhome_query,
    normalize_gpuhome_gpu,
    parse_gpuhome_datacenters,
    parse_gpuhome_products,
)
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import AccessMode, Availability, PriceBasis, PriceLevel, StockLevel
from gpu_radar.core.pricing import calculate_task_cost

NOW = datetime(2026, 12, 24, 7, 30, tzinfo=UTC)

SAMPLE_DATACENTERS: dict[str, object] = {
    "code": 0,
    "message": "Success",
    "data": [
        {"data_center_id": 13, "data_center_name": "上海2区"},
        {"data_center_id": 28, "data_center_name": "江苏A站"},
        {"data_center_id": 19, "data_center_name": "上海4区"},
    ],
}

SAMPLE_PRODUCTS: dict[str, object] = {
    "code": 0,
    "message": "Success",
    "data": [
        {
            "gpu_code": "100089",
            "gpu_name": "CPU",
            "gpu_memory": 0,
            "cpu_per_gpu": 18,
            "mem_per_gpu": 75161927680,
            "gpu_num": 2,
            "current_price": 100,
            "sys_disk_size": 32212254720,
            "data_disk_size": 53687091200,
            "product_skus": [
                {
                    "gpu_sku_id": 147,
                    "gpu_sku_code": "10008914",
                    "datacenter_id": 13,
                    "gpu_num": 2,
                    "current_price": 100,
                    "nodes_left": 3,
                }
            ],
        },
        {
            "gpu_code": "10003",
            "gpu_name": "RTX 5090",
            "gpu_memory": 34359738368,
            "cpu_per_gpu": 18,
            "mem_per_gpu": 64424509440,
            "gpu_num": 1,
            "current_price": 298,
            "sys_disk_size": 32212254720,
            "data_disk_size": 53687091200,
            "product_skus": [
                {
                    "gpu_sku_id": 201,
                    "gpu_sku_code": "1000328",
                    "datacenter_id": 28,
                    "cpu_per_gpu": 18,
                    "mem_per_gpu": 64424509440,
                    "gpu_num": 1,
                    "current_price": 298,
                    "nodes_left": 2,
                },
                {
                    "gpu_sku_id": 202,
                    "gpu_sku_code": "1000319",
                    "datacenter_id": 19,
                    "cpu_per_gpu": 14,
                    "mem_per_gpu": 64424509440,
                    "gpu_num": 1,
                    "current_price": 238,
                    "nodes_left": 0,
                },
            ],
        },
        {
            "gpu_code": "100099",
            "gpu_name": "Tesla T4",
            "gpu_memory": 17179869184,
            "cpu_per_gpu": 8,
            "mem_per_gpu": 34359738368,
            "gpu_num": 2,
            "current_price": 118,
            "sys_disk_size": 32212254720,
            "data_disk_size": 53687091200,
            "product_skus": [
                {
                    "gpu_sku_id": 301,
                    "gpu_sku_code": "10009913",
                    "datacenter_id": 13,
                    "cpu_per_gpu": 8,
                    "mem_per_gpu": 34359738368,
                    "gpu_num": 2,
                    "current_price": 118,
                    "nodes_left": 5,
                }
            ],
        },
    ],
}


def test_parse_gpuhome_products_filters_cpu_and_maps_s3_p2_evidence() -> None:
    dcs = parse_gpuhome_datacenters(SAMPLE_DATACENTERS)
    offers = parse_gpuhome_products(SAMPLE_PRODUCTS, datacenters=dcs, fetched_at=NOW)
    assert len(offers) == 3

    rtx5090_in, rtx5090_out, t4_dual = offers

    assert rtx5090_in.provider == "gpuhome"
    assert rtx5090_in.region == "江苏A站"
    assert rtx5090_in.gpu_model_norm == "RTX 5090"
    assert rtx5090_in.vram_gb == 32
    assert rtx5090_in.gpu_count == 1
    assert rtx5090_in.access_mode == AccessMode.PUBLIC
    assert rtx5090_in.stock_level == StockLevel.S3
    assert rtx5090_in.price_level == PriceLevel.P2
    assert rtx5090_in.availability == Availability.AVAILABLE
    assert rtx5090_in.available_count == 2
    assert rtx5090_in.count_unit == "machine"
    assert rtx5090_in.same_host is True
    assert rtx5090_in.price_basis == PriceBasis.PER_MACHINE
    assert rtx5090_in.raw_price == Decimal("2.98")
    assert rtx5090_in.price_cny_per_gpu_hour == Decimal("2.98")
    assert rtx5090_in.total_cny_per_hour == Decimal("2.98")
    assert rtx5090_in.minimum_charge == Decimal("0.01")
    assert rtx5090_in.disk_gb == 80
    assert rtx5090_in.deep_link == GPUHOME_MARKET_URL
    assert evaluate_evidence(rtx5090_in, now=NOW).is_live
    assert calculate_task_cost(rtx5090_in, 120).effective_task_cost == Decimal("5.96")

    assert rtx5090_out.region == "上海4区"
    assert rtx5090_out.availability == Availability.UNAVAILABLE
    assert rtx5090_out.available_count == 0
    assert not evaluate_evidence(rtx5090_out, now=NOW).is_live

    assert t4_dual.gpu_model_norm == "T4"
    assert t4_dual.region == "上海2区"
    assert t4_dual.gpu_count == 2
    assert t4_dual.cpu == "16C"
    assert t4_dual.ram_gb == 64
    assert t4_dual.raw_price == Decimal("1.18")
    assert t4_dual.price_cny_per_gpu_hour == Decimal("0.59")
    assert t4_dual.available_count == 5
    assert evaluate_evidence(t4_dual, now=NOW).is_live
    assert calculate_task_cost(t4_dual, 120).effective_task_cost == Decimal("2.36")


def test_normalize_gpuhome_gpu_preserves_variants() -> None:
    assert normalize_gpuhome_gpu("RTX 4090-48G") == "RTX 4090-48G"
    assert normalize_gpuhome_gpu("RTX 4090 Lite") == "RTX 4090 Lite"
    assert normalize_gpuhome_gpu("NVIDIA GeForce RTX 4090") == "RTX 4090"
    assert normalize_gpuhome_gpu("Tesla T4") == "T4"


@pytest.mark.asyncio
@respx.mock
async def test_adapter_fetches_caches_datacenters_and_filters_region() -> None:
    now = [NOW]
    dc_route = respx.get(GPUHOME_DATACENTERS_URL).mock(
        return_value=httpx.Response(200, json=SAMPLE_DATACENTERS)
    )
    prod_route = respx.get(GPUHOME_PRODUCTS_URL).mock(
        return_value=httpx.Response(200, json=SAMPLE_PRODUCTS)
    )

    async with httpx.AsyncClient() as client:
        adapter = GpuhomeAdapter(client, dc_cache_ttl_seconds=60, clock=lambda: now[0])
        page_all = await adapter.fetch_offers(default_gpuhome_query())
        assert len(page_all.offers) == 3
        assert dc_route.call_count == 1
        assert prod_route.call_count == 1

        # Second fetch within TTL reuses cached datacenters and filters region cleanly.
        now[0] += timedelta(seconds=30)
        page_region = await adapter.fetch_offers(default_gpuhome_query(region="江苏A站"))
        assert len(page_region.offers) == 1
        assert page_region.offers[0].region == "江苏A站"
        assert dc_route.call_count == 1
        assert prod_route.call_count == 2

        # After cache TTL expires, datacenters refresh.
        now[0] += timedelta(seconds=61)
        await adapter.fetch_offers(default_gpuhome_query())
        assert dc_route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_adapter_handles_429_redirects_and_schema_errors() -> None:
    respx.get(GPUHOME_DATACENTERS_URL).mock(
        return_value=httpx.Response(200, json=SAMPLE_DATACENTERS)
    )
    respx.get(GPUHOME_PRODUCTS_URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "45"})
    )

    async with httpx.AsyncClient() as client:
        adapter = GpuhomeAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc_info:
            await adapter.fetch_offers(default_gpuhome_query())
        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_after_seconds == 45

    respx.reset()
    respx.get(GPUHOME_DATACENTERS_URL).mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example/steal"})
    )
    async with httpx.AsyncClient() as client:
        adapter = GpuhomeAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc_info:
            await adapter.fetch_offers(default_gpuhome_query())
        assert exc_info.value.status_code == 200


@pytest.mark.parametrize(
    "bad_sku",
    [
        {"gpu_sku_id": 1, "datacenter_id": 13, "gpu_num": 1, "current_price": -1, "nodes_left": 1},
        {
            "gpu_sku_id": 1,
            "datacenter_id": 13,
            "gpu_num": 1,
            "current_price": 100,
            "nodes_left": -1,
        },
        {
            "gpu_sku_id": 1,
            "datacenter_id": 13,
            "gpu_num": 1,
            "current_price": True,
            "nodes_left": 1,
        },
        {
            "gpu_sku_id": 1,
            "datacenter_id": 13,
            "gpu_num": 0,
            "current_price": 100,
            "nodes_left": 1,
        },
    ],
)
def test_parse_gpuhome_products_rejects_corrupt_skus(bad_sku: dict[str, object]) -> None:
    payload: dict[str, object] = {
        "code": 0,
        "data": [
            {
                "gpu_name": "RTX 4090",
                "gpu_memory": 25769803776,
                "product_skus": [bad_sku],
            }
        ],
    }
    with pytest.raises(AdapterError) as exc_info:
        parse_gpuhome_products(payload, datacenters={13: "上海2区"}, fetched_at=NOW)
    assert exc_info.value.status_code == 200


@pytest.mark.parametrize(
    "bad_sku",
    [
        # Bool gpu_num / price must never silently fall back to valid parent fields (R2 P1-04)
        {
            "gpu_sku_id": 1,
            "datacenter_id": 13,
            "gpu_num": True,
            "current_price": True,
            "nodes_left": 2,
        },
        {
            "gpu_sku_id": 1,
            "datacenter_id": 13,
            "gpu_num": 1,
            "current_price": "145",
            "nodes_left": 2,
        },
        {
            "gpu_sku_id": 1,
            "datacenter_id": 13,
            "gpu_num": 4,
            "current_price": "145",
            "nodes_left": 2,
        },
        # Cross-card-count inheritance from 1-GPU parent price is forbidden
        {"gpu_sku_id": 1, "datacenter_id": 13, "gpu_num": 4, "nodes_left": 2},
        {
            "gpu_sku_id": 1,
            "datacenter_id": 13,
            "gpu_num": 4,
            "current_price": None,
            "nodes_left": 2,
        },
        # Malformed optional CPU/memory must fail rather than fall back
        {
            "gpu_sku_id": 1,
            "datacenter_id": 13,
            "gpu_num": 1,
            "current_price": 145,
            "cpu_per_gpu": True,
            "nodes_left": 2,
        },
    ],
)
def test_p1_04_rejects_corrupt_sku_fields_even_with_valid_parent_price(
    bad_sku: dict[str, object],
) -> None:
    payload: dict[str, object] = {
        "code": 0,
        "data": [
            {
                "gpu_name": "RTX 4090",
                "gpu_memory": 25769803776,
                "gpu_num": 1,
                "current_price": 145,
                "cpu_per_gpu": 12,
                "mem_per_gpu": 34359738368,
                "product_skus": [bad_sku],
            }
        ],
    }
    with pytest.raises(AdapterError) as exc_info:
        parse_gpuhome_products(payload, datacenters={13: "上海2区"}, fetched_at=NOW)
    assert exc_info.value.status_code == 200


def test_p1_04_allows_parent_inheritance_only_when_card_count_matches() -> None:
    payload: dict[str, object] = {
        "code": 0,
        "data": [
            {
                "gpu_name": "RTX 4090",
                "gpu_memory": 25769803776,
                "gpu_num": 2,
                "current_price": 290,
                "product_skus": [
                    {"gpu_sku_id": 10, "datacenter_id": 13, "nodes_left": 1},
                    {
                        "gpu_sku_id": 11,
                        "datacenter_id": 13,
                        "gpu_num": 4,
                        "current_price": 580,
                        "nodes_left": 1,
                    },
                ],
            }
        ],
    }
    offers = parse_gpuhome_products(payload, datacenters={13: "上海2区"}, fetched_at=NOW)
    assert len(offers) == 2
    assert offers[0].gpu_count == 2 and offers[0].raw_price == Decimal("2.90")
    assert offers[1].gpu_count == 4 and offers[1].raw_price == Decimal("5.80")


@pytest.mark.asyncio
async def test_p1_08_gpuhome_strips_cookies_per_hop_without_clearing_shared_jar() -> None:
    seen_public_headers: list[dict[str, str]] = []
    prod_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal prod_hits
        url = str(request.url)
        if url == "https://private.example/ping":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "priv=keep; Path=/"},
                json={"cookie": request.headers.get("cookie", "")},
            )
        seen_public_headers.append({k.lower(): v for k, v in request.headers.items()})
        if url == GPUHOME_DATACENTERS_URL:
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=dc_cookie; Path=/"},
                json=SAMPLE_DATACENTERS,
            )
        prod_hits += 1
        if prod_hits == 1:
            return httpx.Response(
                302,
                headers={
                    "Location": GPUHOME_PRODUCTS_URL,
                    "Set-Cookie": "sid=redir_cookie; Path=/",
                },
            )
        return httpx.Response(
            200,
            headers={"Set-Cookie": "sid=prod_cookie; Path=/"},
            json=SAMPLE_PRODUCTS,
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        # Pre-seed a private cookie on the shared client
        await client.get("https://private.example/ping")
        adapter = GpuhomeAdapter(client, clock=lambda: NOW)
        await adapter.fetch_offers(default_gpuhome_query())
        # Second round must still send zero Cookie / Authorization headers
        await adapter.fetch_offers(default_gpuhome_query())
        # Private cookie jar on the shared client must remain intact
        priv_resp = await client.get("https://private.example/ping")
        assert "priv=keep" in priv_resp.json()["cookie"]

    assert len(seen_public_headers) == 4
    for hdrs in seen_public_headers:
        assert "cookie" not in hdrs and "authorization" not in hdrs


@pytest.mark.asyncio
async def test_p1_10_gpuhome_enforces_depth_label_and_expansion_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Deep JSON nesting rejected before json.loads recursion
    deep_json = "[" * 40 + "]" * 40

    def deep_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == GPUHOME_DATACENTERS_URL:
            return httpx.Response(200, json=SAMPLE_DATACENTERS)
        return httpx.Response(200, text=deep_json)

    async with httpx.AsyncClient(transport=httpx.MockTransport(deep_handler)) as client:
        adapter = GpuhomeAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_gpuhome_query())
        assert exc.value.status_code == 200

    # Overlong label rejected
    long_label_payload: dict[str, object] = {
        "code": 0,
        "data": [
            {
                "gpu_name": "X" * 129,
                "gpu_memory": 25769803776,
                "product_skus": [
                    {
                        "gpu_sku_id": 1,
                        "datacenter_id": 13,
                        "gpu_num": 1,
                        "current_price": 100,
                        "nodes_left": 1,
                    }
                ],
            }
        ],
    }
    with pytest.raises(AdapterError):
        parse_gpuhome_products(long_label_payload, datacenters={13: "上海2区"}, fetched_at=NOW)

    # Exact expansion boundary passes; +1 fails whole snapshot (never partial)
    import gpu_radar.adapters.gpuhome as gpuhome_mod

    monkeypatch.setattr(gpuhome_mod, "MAX_SKUS", 3)
    dcs = parse_gpuhome_datacenters(SAMPLE_DATACENTERS)
    assert len(parse_gpuhome_products(SAMPLE_PRODUCTS, datacenters=dcs, fetched_at=NOW)) == 3
    monkeypatch.setattr(gpuhome_mod, "MAX_SKUS", 2)
    with pytest.raises(AdapterError):
        parse_gpuhome_products(SAMPLE_PRODUCTS, datacenters=dcs, fetched_at=NOW)


@pytest.mark.asyncio
async def test_rejects_wrong_product_scope_or_page() -> None:
    async with httpx.AsyncClient() as client:
        adapter = GpuhomeAdapter(client, clock=lambda: NOW)
        for bad_query in (
            OfferQuery(
                product="other",
                credential_scope="public",
                region="all",
                endpoint="/api/v1/products/list",
            ),
            OfferQuery(
                product="gpuhome_gpu",
                credential_scope="private-acct",
                region="all",
                endpoint="/api/v1/products/list",
            ),
            OfferQuery(
                product="gpuhome_gpu",
                credential_scope="public",
                region="all",
                endpoint="/api/v1/products/list",
                page="2",
            ),
        ):
            with pytest.raises(AdapterError):
                await adapter.fetch_offers(bad_query)


def test_p2_08_gpuhome_vram_uses_conservative_floor_and_sub_1gib_is_none() -> None:
    gib = 1024 * 1024 * 1024

    def _payload(vram_bytes: int) -> dict[str, object]:
        return {
            "code": 0,
            "data": [
                {
                    "gpu_name": "RTX 4090",
                    "gpu_memory": vram_bytes,
                    "product_skus": [
                        {
                            "gpu_sku_id": 1,
                            "datacenter_id": 13,
                            "gpu_num": 1,
                            "current_price": 145,
                            "nodes_left": 2,
                        }
                    ],
                }
            ],
        }

    # Sub-1 GiB must not inflate to 1 GB (stays None so min_vram_gb >= 1 never false-matches).
    sub_1_offer = parse_gpuhome_products(
        _payload(512 * 1024 * 1024), datacenters={13: "上海2区"}, fetched_at=NOW
    )[0]
    assert sub_1_offer.vram_gb is None

    just_under_1_offer = parse_gpuhome_products(
        _payload(gib - 1), datacenters={13: "上海2区"}, fetched_at=NOW
    )[0]
    assert just_under_1_offer.vram_gb is None

    # 23.6 GiB must floor conservatively to 23 (never round up to bypass a 24 GB threshold).
    under_24_offer = parse_gpuhome_products(
        _payload(int(23.6 * gib)), datacenters={13: "上海2区"}, fetched_at=NOW
    )[0]
    assert under_24_offer.vram_gb == 23

    # Exact 24 GiB passes 24 cleanly.
    exact_24_offer = parse_gpuhome_products(
        _payload(24 * gib), datacenters={13: "上海2区"}, fetched_at=NOW
    )[0]
    assert exact_24_offer.vram_gb == 24


@pytest.mark.asyncio
async def test_p2_09_gpuhome_endpoint_query_and_redirect_bounds() -> None:
    # 1. Valid same-endpoint redirects (gpuhome.cc -> www.gpuhome.cc) succeed.
    def valid_redirect_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == GPUHOME_DATACENTERS_URL:
            return httpx.Response(
                302,
                headers={"Location": "https://www.gpuhome.cc/api/v1/data_center/tag?d_type=all"},
            )
        if url == "https://www.gpuhome.cc/api/v1/data_center/tag?d_type=all":
            return httpx.Response(200, json=SAMPLE_DATACENTERS)
        if url == GPUHOME_PRODUCTS_URL:
            return httpx.Response(
                302, headers={"Location": "https://www.gpuhome.cc/api/v1/products/list"}
            )
        return httpx.Response(200, json=SAMPLE_PRODUCTS)

    async with httpx.AsyncClient(transport=httpx.MockTransport(valid_redirect_handler)) as client:
        adapter = GpuhomeAdapter(client, clock=lambda: NOW)
        page = await adapter.fetch_offers(default_gpuhome_query())
        assert len(page.offers) == 3

    # 2. Extra/arbitrary query params or cross-endpoint redirects on products endpoint are rejected.
    bad_product_targets = (
        "https://gpuhome.cc/api/v1/products/list?",
        "https://gpuhome.cc/api/v1/products/list?region=1",
        "https://gpuhome.cc/api/v1/data_center/tag?d_type=all",
    )
    for target in bad_product_targets:

        def bad_prod_handler(request: httpx.Request, redirect_to: str = target) -> httpx.Response:
            if str(request.url) == GPUHOME_DATACENTERS_URL:
                return httpx.Response(200, json=SAMPLE_DATACENTERS)
            return httpx.Response(302, headers={"Location": redirect_to})

        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_prod_handler)) as client:
            adapter = GpuhomeAdapter(client, clock=lambda: NOW)
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_gpuhome_query())
            assert exc.value.status_code == 200

    # 3. Extra/wrong query params or cross-endpoint redirects on datacenter endpoint are rejected.
    bad_dc_targets = (
        "https://gpuhome.cc/api/v1/data_center/tag",
        "https://gpuhome.cc/api/v1/data_center/tag?d_type=other",
        "https://gpuhome.cc/api/v1/data_center/tag?d_type=all&extra=1",
        "https://gpuhome.cc/api/v1/products/list",
    )
    for target in bad_dc_targets:

        def bad_dc_handler(_request: httpx.Request, redirect_to: str = target) -> httpx.Response:
            return httpx.Response(302, headers={"Location": redirect_to})

        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_dc_handler)) as client:
            adapter = GpuhomeAdapter(client, clock=lambda: NOW)
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_gpuhome_query())
            assert exc.value.status_code == 200

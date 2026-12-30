import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from gpu_radar.adapters.autodl import (
    AUTODL_DEFAULT_APP_VERSION,
    AUTODL_MACHINE_LIST_URL,
    AUTODL_MARKET_URL,
    AUTODL_REGION_LIST_URL,
    AutoDLAdapter,
    default_autodl_query,
    normalize_autodl_gpu,
    parse_autodl_machines,
    parse_autodl_regions,
)
from gpu_radar.adapters.base import AdapterError
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import AccessMode, Availability, PriceBasis, PriceLevel, StockLevel
from gpu_radar.core.pricing import calculate_task_cost
from gpu_radar.core.relay import (
    MemorySecretStore,
    RelayCookie,
    RelayCredentials,
    RelayManager,
)

NOW = datetime(2026, 12, 28, 13, 45, tzinfo=UTC)


def _sample_machine(
    *,
    machine_id: str = "hz8r1wlduy",
    region_name: str = "西北B区",
    gpu_name: str = "RTX 5090",
    gpu_memory: int = 34359738368,
    gpu_idle_num: int = 4,
    payg_price: int = 3140,
    payg: bool = True,
    user_visible_limit: bool = False,
) -> dict[str, object]:
    return {
        "machine_id": machine_id,
        "machine_name": "a***3",
        "machine_alias": "F19机",
        "machine_source": "dfgx",
        "health_status": 0,
        "heart_status": 0,
        "on_line": 2,
        "region_name": region_name,
        "gpu_name": gpu_name,
        "gpu_number": 8,
        "gpu_memory": gpu_memory,
        "chip_corp": "nvidia",
        "cpu_arch": "x86",
        "gpu_used": 8 - gpu_idle_num,
        "gpu_idle_num": gpu_idle_num,
        "max_instance_disk_size": 53687091200,
        "highest_cuda_version": "13.2",
        "driver_version": "595.71.05",
        "cpu_per_gpu": 16,
        "mem_per_gpu": 98784247808,
        "disk_type": "SSD",
        "payg": payg,
        "payg_price": payg_price,
        "user_visible_limit": user_visible_limit,
    }


def _make_credentials(
    cookie_val: str = "session-secret-xyz",
    *,
    authorization: str | None = None,
) -> RelayCredentials:
    headers = {"authorization": SecretStr(authorization)} if authorization else {}
    return RelayCredentials(
        provider="autodl",
        account_alias="relay-default",
        source_origin="https://www.autodl.com",
        cookies=(
            RelayCookie(
                name="sid",
                value=SecretStr(cookie_val),
                domain="www.autodl.com",
                path="/",
            ),
        ),
        headers=headers,
    )


def _sample_regions_payload() -> dict[str, object]:
    return {
        "code": "Success",
        "data": [
            {"region_sign": "west-B", "region_name": "西北B区", "visible": "all"},
            {"region_sign": "bj-B1", "region_name": "北京B区", "visible": "all"},
            {"region_sign": "west-X", "region_name": "西北企业区", "visible": "enterprise"},
            {"region_sign": "west-B", "region_name": "西北B区", "visible": "all"},
        ],
    }


def test_parse_autodl_live_sample_maps_s3_p2_milliyuan_and_same_host_tiers() -> None:
    payload: dict[str, object] = {
        "code": "Success",
        "data": {
            "list": [
                _sample_machine(machine_id="m-live", gpu_idle_num=4, payg_price=3140),
                _sample_machine(machine_id="m-zero", gpu_idle_num=0, payg_price=2980),
                _sample_machine(machine_id="m-cpu", gpu_name="CPU", gpu_memory=0, gpu_idle_num=4),
                _sample_machine(machine_id="m-nopayg", gpu_idle_num=2, payg=False),
                _sample_machine(machine_id="m-limit", gpu_idle_num=2, user_visible_limit=True),
            ]
        },
    }
    offers, raw_count = parse_autodl_machines(payload, fetched_at=NOW)
    assert raw_count == 5

    # m-live has 4 idle GPUs -> emits 1, 2, 4 GPU same-host tiers;
    # m-zero / m-nopayg / m-limit each emit 1-GPU non-live row; m-cpu skipped.
    assert len(offers) == 6
    by_id = {o.offer_id: o for o in offers}

    one_gpu = by_id["autodl:m-live:1"]
    assert one_gpu.provider == "autodl"
    assert one_gpu.product == "autodl"
    assert one_gpu.account_id == "relay-default"
    assert one_gpu.region == "西北B区"
    assert one_gpu.zone == "F19机"
    assert one_gpu.gpu_model_norm == "RTX 5090"
    assert one_gpu.vram_gb == 32
    assert one_gpu.cpu == "16C"
    assert one_gpu.ram_gb == 92
    assert one_gpu.disk_gb == 50
    assert one_gpu.driver == "595.71.05"
    assert one_gpu.access_mode == AccessMode.AUTH_READONLY
    assert one_gpu.stock_level == StockLevel.S3
    assert one_gpu.price_level == PriceLevel.P2
    assert one_gpu.availability == Availability.AVAILABLE
    assert one_gpu.available_count == 4
    assert one_gpu.count_unit == "gpu"
    assert one_gpu.same_host is True
    assert one_gpu.price_basis == PriceBasis.PER_GPU
    assert one_gpu.raw_price == Decimal("3.14")
    assert one_gpu.total_cny_per_hour == Decimal("3.14")
    assert one_gpu.deep_link == AUTODL_MARKET_URL
    assert evaluate_evidence(one_gpu, now=NOW).is_live
    assert calculate_task_cost(one_gpu, 120).effective_task_cost == Decimal("6.28")

    four_gpu = by_id["autodl:m-live:4"]
    assert four_gpu.gpu_count == 4
    assert four_gpu.cpu == "64C"
    assert four_gpu.ram_gb == 368
    assert four_gpu.total_cny_per_hour == Decimal("12.56")
    assert evaluate_evidence(four_gpu, now=NOW).is_live
    assert calculate_task_cost(four_gpu, 120).effective_task_cost == Decimal("25.12")
    assert four_gpu.config_hash != one_gpu.config_hash

    sold_out = by_id["autodl:m-zero:1"]
    assert sold_out.availability == Availability.UNAVAILABLE
    assert sold_out.available_count == 0
    assert not evaluate_evidence(sold_out, now=NOW).is_live

    no_payg = by_id["autodl:m-nopayg:1"]
    assert no_payg.availability == Availability.UNAVAILABLE
    assert not evaluate_evidence(no_payg, now=NOW).is_live

    limited = by_id["autodl:m-limit:1"]
    assert limited.availability == Availability.UNKNOWN
    assert limited.stock_level == StockLevel.S1
    assert not evaluate_evidence(limited, now=NOW).is_live


def test_autodl_vram_conservative_floor_and_gpu_normalization() -> None:
    gib = 1024**3
    payload: dict[str, object] = {
        "code": "Success",
        "data": {
            "list": [
                _sample_machine(machine_id="m-sub1", gpu_memory=512 * 1024**2),
                _sample_machine(machine_id="m-236", gpu_memory=int(23.6 * gib)),
                _sample_machine(machine_id="m-24", gpu_memory=24 * gib),
            ]
        },
    }
    offers, _ = parse_autodl_machines(payload, fetched_at=NOW, card_tiers=(1,))
    by_id = {o.machine_id: o for o in offers}
    assert by_id["m-sub1"].vram_gb is None
    assert by_id["m-236"].vram_gb == 23
    assert by_id["m-24"].vram_gb == 24
    assert normalize_autodl_gpu("NVIDIA GeForce RTX 4090D") == "RTX 4090D"
    assert normalize_autodl_gpu("Tesla A100-SXM4-80GB") == "A100-SXM4-80GB"


@pytest.mark.asyncio
async def test_autodl_adapter_sends_cookie_appversion_paginates_and_isolates_jar() -> None:
    store = MemorySecretStore()
    manager = RelayManager(store)
    manager.save_credentials(_make_credentials("fresh-cookie-val", authorization="raw-jwt-token"))

    now = NOW
    region_calls = 0
    seen_requests: list[tuple[dict[str, str], dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal region_calls
        if str(request.url) == "https://www.autodl.com/seed":
            return httpx.Response(200, headers={"Set-Cookie": "sid=stale-jar; Path=/"})
        if str(request.url) == AUTODL_REGION_LIST_URL:
            assert request.method == "GET"
            hdrs = {k.lower(): v for k, v in request.headers.items()}
            assert "cookie" not in hdrs
            assert "authorization" not in hdrs
            assert hdrs["appversion"] == AUTODL_DEFAULT_APP_VERSION
            region_calls += 1
            return httpx.Response(200, json=_sample_regions_payload())
        assert str(request.url) == AUTODL_MACHINE_LIST_URL
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(({k.lower(): v for k, v in request.headers.items()}, body))
        page_idx = body["page_index"]
        if page_idx == 1:
            return httpx.Response(
                200,
                json={
                    "code": "Success",
                    "data": {
                        "list": [
                            _sample_machine(machine_id="p1-a", gpu_idle_num=1, payg_price=2000),
                            _sample_machine(machine_id="p1-b", gpu_idle_num=1, payg_price=2100),
                        ]
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "code": "Success",
                "data": {
                    "list": [_sample_machine(machine_id="p2-a", gpu_idle_num=1, payg_price=2200)]
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Seed a stale cookie into shared client jar; AutoDLAdapter must ignore it.
        await client.get("https://www.autodl.com/seed")
        adapter = AutoDLAdapter(
            client,
            lambda alias: manager.get_credentials("autodl", alias),
            page_size=2,
            max_pages=2,
            clock=lambda: now,
        )
        query = default_autodl_query()
        page1 = await adapter.fetch_offers(query)
        assert len(page1.offers) == 2
        assert page1.next_page == "2"

        page2 = await adapter.fetch_offers(replace(query, page="2"))
        assert len(page2.offers) == 1
        assert page2.next_page is None
        # Region list is cached for 30 minutes across pages.
        assert region_calls == 1

        # Advance past 30-minute TTL -> refreshes region list.
        now = NOW + timedelta(minutes=31)
        await adapter.fetch_offers(query)
        assert region_calls == 2

    assert len(seen_requests) == 3
    for hdrs, body in seen_requests:
        assert hdrs["cookie"] == "sid=fresh-cookie-val"
        assert "stale-jar" not in hdrs["cookie"]
        assert hdrs["authorization"] == "raw-jwt-token"
        assert hdrs["appversion"] == AUTODL_DEFAULT_APP_VERSION
        assert body["charge_type"] == "payg"
        assert body["gpu_idle_num"] == 1
        assert body["default_order"] is True
        assert body["pay_price_order"] == ""
        assert body["region_sign_list"] == ["west-B", "bj-B1"]


def test_parse_autodl_regions_filters_enterprise_and_rejects_empty() -> None:
    assert parse_autodl_regions(_sample_regions_payload()) == ("west-B", "bj-B1")
    assert parse_autodl_regions({"code": "OK", "data": [{"region_sign": "west-C"}]}) == ("west-C",)

    with pytest.raises(AdapterError) as exc_only_ent:
        parse_autodl_regions(
            {
                "code": "Success",
                "data": [{"region_sign": "west-X", "visible": "enterprise"}],
            }
        )
    assert exc_only_ent.value.status_code == 200

    with pytest.raises(AdapterError) as exc_empty:
        parse_autodl_regions({"code": "Success", "data": []})
    assert exc_empty.value.status_code == 200


@pytest.mark.asyncio
async def test_autodl_adapter_circuit_breakers_for_missing_auth_401_429_and_captcha() -> None:
    store = MemorySecretStore()
    manager = RelayManager(store)

    # 1. Missing credentials -> 401 with zero network calls
    called = False

    def should_not_call(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(should_not_call)) as client:
        adapter = AutoDLAdapter(
            client, lambda alias: manager.get_credentials("autodl", alias), clock=lambda: NOW
        )
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_autodl_query())
        assert exc.value.status_code == 401
        assert not called

    # 2. HTTP 401, 429, HTML captcha challenge, and JSON auth/captcha codes
    manager.save_credentials(_make_credentials("super-secret-cookie"))
    cases = [
        (httpx.Response(401, text="Unauthorized"), 401, False),
        (httpx.Response(429, headers={"Retry-After": "90"}), 429, False),
        (httpx.Response(200, text="<html><body>请完成滑块验证 captcha</body></html>"), 403, True),
        (httpx.Response(200, json={"code": "TokenInvalid", "msg": "登录已失效"}), 401, False),
        (httpx.Response(200, json={"code": "RiskControl", "msg": "触发风控验证"}), 403, True),
    ]
    for resp, expected_status, expected_captcha in cases:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r, r=resp: r)) as client:
            adapter = AutoDLAdapter(
                client,
                lambda alias: manager.get_credentials("autodl", alias),
                region_sign_list=("west-B",),
                clock=lambda: NOW,
            )
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_autodl_query())
            assert exc.value.status_code == expected_status
            assert exc.value.captcha is expected_captcha
            assert "super-secret-cookie" not in str(exc.value)


@pytest.mark.asyncio
async def test_autodl_adapter_blocks_bad_redirects_and_deep_json() -> None:
    store = MemorySecretStore()
    manager = RelayManager(store)
    manager.save_credentials(_make_credentials())

    bad_targets = (
        "https://evil.example/api/v1/user/machine/list",
        "https://www.autodl.com/api/v1/user/machine/list?extra=1",
        "https://www.autodl.com/api/v1/other",
    )
    for target in bad_targets:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _r, loc=target: httpx.Response(302, headers={"Location": loc})
            )
        ) as client:
            adapter = AutoDLAdapter(
                client,
                lambda alias: manager.get_credentials("autodl", alias),
                region_sign_list=("west-B",),
                clock=lambda: NOW,
            )
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_autodl_query())
            assert exc.value.status_code == 200

    # Bad redirect on region list endpoint is also blocked.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                302, headers={"Location": "https://evil.example/api/v1/region/list"}
            )
        )
    ) as client:
        adapter = AutoDLAdapter(
            client, lambda alias: manager.get_credentials("autodl", alias), clock=lambda: NOW
        )
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_autodl_query())
        assert exc.value.status_code == 200

    deep_json = "{" + '"a":' * 35 + "1" + "}" * 35
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=deep_json))
    ) as client:
        adapter = AutoDLAdapter(
            client,
            lambda alias: manager.get_credentials("autodl", alias),
            region_sign_list=("west-B",),
            clock=lambda: NOW,
        )
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_autodl_query())
        assert exc.value.status_code == 200


def test_autodl_p1_07_contradictory_inventory_downgrades_to_reference() -> None:
    """P1-07: contradictory total/used/idle counts must never emit live multi-GPU offers."""
    conflict_cases = (
        {**_sample_machine(gpu_idle_num=4), "gpu_total_num": 1, "gpu_used_num": 1},
        {**_sample_machine(gpu_idle_num=4), "gpu_all_num": 2, "gpu_order_num": 0},
        {**_sample_machine(gpu_idle_num=2), "gpu_total_num": 4, "gpu_used_num": 3},
        {**_sample_machine(gpu_idle_num=2), "gpu_all_num": 4, "gpu_total_num": 8},
    )
    for row in conflict_cases:
        offers, raw_count = parse_autodl_machines(
            {"code": "Success", "data": {"list": [row]}},
            account_id="relay-default",
            fetched_at=NOW,
        )
        assert raw_count == 1
        assert len(offers) == 1
        offer = offers[0]
        assert offer.gpu_count == 1
        assert offer.stock_level == StockLevel.S1
        assert offer.availability == Availability.UNKNOWN
        assert offer.available_count is None
        assert not evaluate_evidence(offer, now=NOW).is_live

    # Malformed optional total/used fields (bool or negative) raise AdapterError.
    for bad in (
        {**_sample_machine(gpu_idle_num=2), "gpu_total_num": True},
        {**_sample_machine(gpu_idle_num=2), "gpu_used_num": -1},
    ):
        with pytest.raises(AdapterError):
            parse_autodl_machines(
                {"code": "Success", "data": {"list": [bad]}},
                account_id="relay-default",
                fetched_at=NOW,
            )

    # Consistent optional totals keep normal live multi-GPU offers.
    consistent = {**_sample_machine(gpu_idle_num=4), "gpu_total_num": 8, "gpu_used_num": 4}
    ok_offers, _ = parse_autodl_machines(
        {"code": "Success", "data": {"list": [consistent]}},
        account_id="relay-default",
        fetched_at=NOW,
    )
    assert [o.gpu_count for o in ok_offers] == [1, 2, 4]
    assert all(evaluate_evidence(o, now=NOW).is_live for o in ok_offers)


@pytest.mark.asyncio
async def test_autodl_p1_02_and_p1_06_stream_abort_403_and_truncation_flag() -> None:
    """P1-02: 401/403 keeps status_code even if body stream aborts; P1-06: marks truncated page."""
    store = MemorySecretStore()
    manager = RelayManager(store)
    manager.save_credentials(_make_credentials())

    class _AbortingStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"access denied"
            raise httpx.ReadError("connection reset mid-body")

        async def aclose(self) -> None:
            return None

    for status in (401, 403):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _r, st=status: httpx.Response(st, stream=_AbortingStream())
            )
        ) as client:
            adapter = AutoDLAdapter(
                client,
                lambda alias: manager.get_credentials("autodl", alias),
                region_sign_list=("west-B",),
                clock=lambda: NOW,
            )
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_autodl_query())
            assert exc.value.status_code == status

    # P1-06: full last page at max_pages marks OfferPage.complete=False.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={"code": "Success", "data": {"list": [_sample_machine(machine_id="m-1")]}},
            )
        )
    ) as client:
        adapter = AutoDLAdapter(
            client,
            lambda alias: manager.get_credentials("autodl", alias),
            region_sign_list=("west-B",),
            page_size=1,
            max_pages=2,
            clock=lambda: NOW,
        )
        p1 = await adapter.fetch_offers(default_autodl_query())
        assert p1.next_page == "2" and p1.complete is True
        p2 = await adapter.fetch_offers(replace(default_autodl_query(), page="2"))
        assert p2.next_page is None and p2.complete is False

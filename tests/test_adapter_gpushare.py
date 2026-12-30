from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from gpu_radar.adapters.base import AdapterError
from gpu_radar.adapters.gpushare import (
    GPUSHARE_CONSOLE_URL,
    GPUSHARE_MACHINE_LIST_URL,
    GpushareAdapter,
    default_gpushare_query,
    normalize_gpushare_gpu,
    parse_gpushare_machines,
)
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import AccessMode, Availability, PriceBasis, PriceLevel, StockLevel
from gpu_radar.core.pricing import calculate_task_cost
from gpu_radar.core.relay import (
    MemorySecretStore,
    RelayCookie,
    RelayCredentials,
    RelayManager,
)

NOW = datetime(2026, 12, 29, 11, 15, tzinfo=UTC)


def _sample_machine(
    *,
    machine_id: str = "MACHwCu1jy9xFuSNyeQFVNTi",
    machine_name: str = "111新",
    region_name: str = "华中",
    gpu_name: str = "5090-32G",
    base_gpu_name: str = "NVIDIA GeForce RTX 5090",
    gpu_memory: str = "32 GB",
    gpu_num: int = 4,
    gpu_used: int = 1,
    payg_price: str = "3.90",
    payg_enable: int = 1,
    include_payg: bool = True,
    is_online: bool = True,
    status: int = 1,
) -> dict[str, object]:
    skus: list[dict[str, object]] = [
        {"skuName": "daily", "price": "88.00", "status": 1, "enable": 1},
    ]
    if include_payg:
        skus.insert(
            0,
            {
                "skuName": "payg",
                "price": payg_price,
                "originPrice": "6.00",
                "status": 1,
                "enable": payg_enable,
            },
        )
    return {
        "machineId": machine_id,
        "machineName": machine_name,
        "regionName": region_name,
        "regionId": "cn-central",
        "gpuName": gpu_name,
        "gpuNum": gpu_num,
        "gpuUsed": gpu_used,
        "status": status,
        "isOnline": is_online,
        "baseInfo": {
            "cpuCoreNum": 64,
            "memoryTotal": str(256 * 1024**3),
            "gpuName": base_gpu_name,
            "gpuDriverVersion": "570.124.06",
            "gpuMemory": gpu_memory,
            "vmType": "docker",
        },
        "skuList": skus,
    }


def _make_credentials(cookie_val: str = "gpushare-sample-val") -> RelayCredentials:
    return RelayCredentials(
        provider="gpushare",
        account_alias="relay-default",
        source_origin="https://gpushare.com",
        cookies=(
            RelayCookie(
                name="gpu_share_token",
                value=SecretStr(cookie_val),
                domain="gpushare.com",
                path="/",
            ),
        ),
    )


def test_parse_gpushare_machines_maps_s3_p2_and_same_host_tiers() -> None:
    payload: dict[str, object] = {
        "status": 0,
        "msg": "请求成功",
        "data": {
            "total": 4,
            "list": [
                _sample_machine(machine_id="m-live", gpu_num=4, gpu_used=1, payg_price="3.90"),
                _sample_machine(
                    machine_id="m-empty-name",
                    machine_name="",
                    gpu_num=4,
                    gpu_used=4,
                    payg_price="0.80",
                ),
                _sample_machine(
                    machine_id="m-offline", gpu_num=4, gpu_used=0, is_online=False, payg_price="1.5"
                ),
                _sample_machine(machine_id="m-nopayg", include_payg=False),
            ],
        },
    }
    offers, raw_count, total_count = parse_gpushare_machines(payload, fetched_at=NOW)
    assert raw_count == 4
    assert total_count == 4

    # m-live has 3 idle -> emits 1 & 2 tiers; m-empty-name & m-offline emit 1-GPU UNAVAILABLE;
    # m-nopayg skipped.
    assert len(offers) == 4
    by_id = {o.offer_id: o for o in offers}

    one = by_id["gpushare:m-live:1"]
    assert one.provider == "gpushare"
    assert one.product == "gpushare"
    assert one.account_id == "relay-default"
    assert one.region == "华中"
    assert one.zone == "111新"
    assert one.gpu_model_norm == "RTX 5090"
    assert one.vram_gb == 32
    assert one.cpu == "16C"
    assert one.ram_gb == 64
    assert one.disk_gb is None
    assert one.driver == "570.124.06"
    assert one.access_mode == AccessMode.AUTH_READONLY
    assert one.stock_level == StockLevel.S3
    assert one.price_level == PriceLevel.P2
    assert one.availability == Availability.AVAILABLE
    assert one.available_count == 3
    assert one.same_host is True
    assert one.price_basis == PriceBasis.PER_GPU
    assert one.price_cny_per_gpu_hour == Decimal("3.90")
    assert one.deep_link == GPUSHARE_CONSOLE_URL
    assert evaluate_evidence(one, now=NOW).is_live
    assert calculate_task_cost(one, 120).effective_task_cost == Decimal("7.80")

    two = by_id["gpushare:m-live:2"]
    assert two.gpu_count == 2
    assert two.cpu == "32C"
    assert two.ram_gb == 128
    assert two.total_cny_per_hour == Decimal("7.80")

    sold_out = by_id["gpushare:m-empty-name:1"]
    assert sold_out.zone is None
    assert sold_out.availability == Availability.UNAVAILABLE
    assert sold_out.available_count == 0

    offline = by_id["gpushare:m-offline:1"]
    assert offline.availability == Availability.UNAVAILABLE
    assert offline.available_count == 0

    assert normalize_gpushare_gpu("NVIDIA GeForce RTX 4090") == "RTX 4090"
    assert normalize_gpushare_gpu("NVIDIA A800 80GB PCIe") == "A800 80GB PCIe"

    # Machines omitting regionName/regionId fall back to netdisk.name or default region.
    no_region_row = _sample_machine(machine_id="m-noreg", gpu_num=1, gpu_used=0)
    no_region_row.pop("regionName")
    no_region_row.pop("regionId")
    no_region_row["netdisk"] = {"name": "分区1"}
    fallback_offers, _, _ = parse_gpushare_machines(
        {"status": 0, "data": {"list": [no_region_row]}}, fetched_at=NOW
    )
    assert fallback_offers[0].region == "分区1"

    no_region_row["netdisk"] = None
    default_offers, _, _ = parse_gpushare_machines(
        {"status": 0, "data": {"list": [no_region_row]}}, fetched_at=NOW
    )
    assert default_offers[0].region == "默认区"


@pytest.mark.asyncio
async def test_gpushare_adapter_derives_bearer_paginates_and_isolates_jar() -> None:
    store = MemorySecretStore()
    manager = RelayManager(store)
    manager.save_credentials(_make_credentials("fresh-jwt-token"))

    seen_requests: list[tuple[dict[str, str], dict[str, list[str]]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://api.gpushare.com/seed":
            return httpx.Response(200, headers={"Set-Cookie": "gpu_share_token=stale-jar; Path=/"})
        assert str(request.url).split("?", 1)[0] == GPUSHARE_MACHINE_LIST_URL
        qs = parse_qs(request.url.query.decode("utf-8"))
        seen_requests.append(({k.lower(): v for k, v in request.headers.items()}, qs))
        pn = int(qs["pn"][0])
        if pn == 1:
            return httpx.Response(
                200,
                json={
                    "status": 0,
                    "msg": "请求成功",
                    "data": {
                        "total": 3,
                        "list": [
                            _sample_machine(machine_id="p1-a", gpu_num=1, gpu_used=0),
                            _sample_machine(machine_id="p1-b", gpu_num=1, gpu_used=0),
                        ],
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "status": 0,
                "msg": "请求成功",
                "data": {
                    "total": 3,
                    "list": [_sample_machine(machine_id="p2-a", gpu_num=1, gpu_used=0)],
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await client.get("https://api.gpushare.com/seed")
        adapter = GpushareAdapter(
            client,
            lambda alias: manager.get_credentials("gpushare", alias),
            page_size=2,
            max_pages=2,
            clock=lambda: NOW,
        )
        query = default_gpushare_query()
        page1 = await adapter.fetch_offers(query)
        assert len(page1.offers) == 2
        assert page1.next_page == "2"

        page2 = await adapter.fetch_offers(replace(query, page="2"))
        assert len(page2.offers) == 1
        assert page2.next_page is None

    assert len(seen_requests) == 2
    for hdrs, qs in seen_requests:
        assert hdrs["authorization"] == "Bearer fresh-jwt-token"
        assert hdrs["cookie"] == "gpu_share_token=fresh-jwt-token"
        assert "stale-jar" not in hdrs["cookie"]
        assert qs["vmType"] == ["docker"]
        assert qs["minGpuNum"] == ["1"]


@pytest.mark.asyncio
async def test_gpushare_adapter_circuit_breakers_missing_auth_401_429_captcha_and_redirects() -> (
    None
):
    store = MemorySecretStore()
    manager = RelayManager(store)

    called = False

    def should_not_call(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(should_not_call)) as client:
        adapter = GpushareAdapter(
            client, lambda alias: manager.get_credentials("gpushare", alias), clock=lambda: NOW
        )
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_gpushare_query())
        assert exc.value.status_code == 401
        assert not called

    manager.save_credentials(_make_credentials("super-secret-jwt"))
    cases = [
        (httpx.Response(401, json={"status": "401", "msg": "Authentication Failed"}), 401, False),
        (httpx.Response(429, headers={"Retry-After": "90"}), 429, False),
        (httpx.Response(200, text="<html><body>请完成滑块验证 captcha</body></html>"), 403, True),
        (httpx.Response(200, json={"status": "401", "msg": "Authentication Failed"}), 401, False),
        (httpx.Response(200, json={"status": 403, "msg": "触发风控验证"}), 403, True),
    ]
    for resp, expected_status, expected_captcha in cases:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r, r=resp: r)) as client:
            adapter = GpushareAdapter(
                client, lambda alias: manager.get_credentials("gpushare", alias), clock=lambda: NOW
            )
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_gpushare_query())
            assert exc.value.status_code == expected_status
            assert exc.value.captcha is expected_captcha
            assert "super-secret-jwt" not in str(exc.value)

    bad_targets = (
        "https://evil.example/app/api/market/machine/list",
        "https://api.gpushare.com/app/api/other",
    )
    for target in bad_targets:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _r, loc=target: httpx.Response(302, headers={"Location": loc})
            )
        ) as client:
            adapter = GpushareAdapter(
                client, lambda alias: manager.get_credentials("gpushare", alias), clock=lambda: NOW
            )
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_gpushare_query())
            assert exc.value.status_code == 200


@pytest.mark.asyncio
async def test_gpushare_p1_02_and_p1_06_stream_abort_403_and_truncation_contract() -> None:
    """P1-02: 401/403 preserves status on stream abort; P1-06: total mismatch & truncation."""
    store = MemorySecretStore()
    manager = RelayManager(store)
    manager.save_credentials(_make_credentials("tok-p1"))

    class _AbortingStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"forbidden"
            raise httpx.ReadError("reset")

        async def aclose(self) -> None:
            return None

    for status in (401, 403):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _r, st=status: httpx.Response(st, stream=_AbortingStream())
            )
        ) as client:
            adapter = GpushareAdapter(
                client, lambda alias: manager.get_credentials("gpushare", alias), clock=lambda: NOW
            )
            with pytest.raises(AdapterError) as exc:
                await adapter.fetch_offers(default_gpushare_query())
            assert exc.value.status_code == status

    # P1-06: total=3 with page_size=1 and max_pages=2 marks page 2 complete=False.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "status": "0",
                    "data": {"total": 3, "list": [_sample_machine(machine_id="m-1")]},
                },
            )
        )
    ) as client:
        adapter = GpushareAdapter(
            client,
            lambda alias: manager.get_credentials("gpushare", alias),
            page_size=1,
            max_pages=2,
            clock=lambda: NOW,
        )
        p1 = await adapter.fetch_offers(default_gpushare_query())
        assert p1.next_page == "2" and p1.complete is True
        p2 = await adapter.fetch_offers(replace(default_gpushare_query(), page="2"))
        assert p2.next_page is None and p2.complete is False

    # P1-06: total=3 with empty first page raises AdapterError instead of empty snapshot.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"status": "0", "data": {"total": 3, "list": []}})
        )
    ) as client:
        adapter = GpushareAdapter(
            client, lambda alias: manager.get_credentials("gpushare", alias), clock=lambda: NOW
        )
        with pytest.raises(AdapterError) as exc_empty:
            await adapter.fetch_offers(default_gpushare_query())
        assert exc_empty.value.status_code == 200

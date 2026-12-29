import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest

from gpu_radar.adapters.base import AdapterError
from gpu_radar.adapters.suanjiayun import (
    SUANJIAYUN_AREAS_URL,
    SUANJIAYUN_CONSOLE_URL,
    SUANJIAYUN_REALTIME_URL,
    SuanjiayunAdapter,
    default_suanjiayun_query,
    normalize_suanjiayun_gpu,
    parse_suanjiayun_areas,
    parse_suanjiayun_nodes,
)
from gpu_radar.core.evidence import evaluate_evidence
from gpu_radar.core.models import AccessMode, Availability, PriceBasis, PriceLevel, StockLevel
from gpu_radar.core.pricing import calculate_task_cost

NOW = datetime(2026, 12, 29, 11, 0, tzinfo=UTC)


def _sample_node(
    *,
    node_id: str = "66ee5df5d45d0000d700435a",
    name: str = "GPU3020",
    area_name: str = "西南A区",
    gpu_name: str = "RTX 4090",
    vram_label: str | None = "24GB",
    gpu_sum: int = 8,
    gpu_used: int = 4,
    amount_price: Decimal = Decimal("1.98"),
    container_type: str = "docker",
    driver: str = "595.71.05",
    version_type: int = 0,
) -> dict[str, object]:
    params: list[dict[str, object]] = []
    if vram_label is not None:
        params.append({"name": "显存", "value": vram_label, "key": "xc"})
    return {
        "nodeId": node_id,
        "name": name,
        "area": {"id": "area-1", "name": area_name},
        "gpuType": {"id": "gpu-1", "name": gpu_name, "parameter": params},
        "amountPrice": amount_price,
        "price": {"unit": "小时", "value": amount_price},
        "cpusEachGPU": 16,
        "memoryEachGPU": 90,
        "dataDisk": 50,
        "systemDisk": 30,
        "driver": driver,
        "gpuSum": gpu_sum,
        "gpuUsed": gpu_used,
        "versionType": version_type,
        "containerType": container_type,
    }


def test_parse_suanjiayun_nodes_maps_s3_p2_offline_and_skips_non_gpu() -> None:
    payload = [
        _sample_node(node_id="n-live", gpu_sum=8, gpu_used=4, amount_price=Decimal("1.98")),
        _sample_node(
            node_id="n-offline",
            gpu_name="NVIDIA L40S",
            vram_label=None,
            gpu_sum=8,
            gpu_used=0,
            container_type="offline",
            amount_price=Decimal("5.08"),
        ),
        _sample_node(node_id="n-zero", gpu_sum=8, gpu_used=8, amount_price=Decimal("1.88")),
        _sample_node(
            node_id="n-cpu",
            gpu_name="无GPU",
            vram_label="0GB",
            gpu_sum=8,
            gpu_used=7,
            driver="-",
            amount_price=Decimal("0.13"),
        ),
    ]
    offers = parse_suanjiayun_nodes(payload, version_type=0, fetched_at=NOW)
    # n-live has 4 idle -> emits 1, 2, 4 tiers;
    # n-offline & n-zero emit 1-GPU UNAVAILABLE; n-cpu skipped.
    assert len(offers) == 5
    by_id = {o.offer_id: o for o in offers}

    one = by_id["suanjiayun:0:n-live:1"]
    assert one.provider == "suanjiayun"
    assert one.product == "suanjiayun_gpu"
    assert one.account_id == "public"
    assert one.region == "西南A区"
    assert one.zone == "GPU3020"
    assert one.gpu_model_norm == "RTX 4090"
    assert one.vram_gb == 24
    assert one.cpu == "16C"
    assert one.ram_gb == 90
    assert one.disk_gb == 50
    assert one.driver == "595.71.05"
    assert one.access_mode == AccessMode.PUBLIC
    assert one.stock_level == StockLevel.S3
    assert one.price_level == PriceLevel.P2
    assert one.availability == Availability.AVAILABLE
    assert one.available_count == 4
    assert one.same_host is True
    assert one.price_basis == PriceBasis.PER_GPU
    assert one.price_cny_per_gpu_hour == Decimal("1.98")
    assert one.deep_link == SUANJIAYUN_CONSOLE_URL
    assert evaluate_evidence(one, now=NOW).is_live
    assert calculate_task_cost(one, 120).effective_task_cost == Decimal("3.96")

    four = by_id["suanjiayun:0:n-live:4"]
    assert four.gpu_count == 4
    assert four.cpu == "64C"
    assert four.ram_gb == 360
    assert four.total_cny_per_hour == Decimal("7.92")

    offline = by_id["suanjiayun:0:n-offline:1"]
    assert offline.gpu_model_norm == "L40S"
    assert offline.vram_gb is None
    assert offline.availability == Availability.UNAVAILABLE
    assert offline.available_count == 0
    assert not evaluate_evidence(offline, now=NOW).is_live

    sold_out = by_id["suanjiayun:0:n-zero:1"]
    assert sold_out.availability == Availability.UNAVAILABLE
    assert sold_out.available_count == 0


def test_suanjiayun_areas_parser_and_gpu_normalization() -> None:
    areas, gpus = parse_suanjiayun_areas(
        [
            {
                "id": "area-a",
                "name": "西南A区",
                "con_deviceTypes": [{"id": "g1", "name": "RTX 4090"}, {"id": "g2"}],
            },
            {
                "id": "area-b",
                "name": "华北A区",
                "con_deviceTypes": [{"id": "g1"}],
            },
        ]
    )
    assert areas == ("area-a", "area-b")
    assert gpus == ("g1", "g2")
    assert normalize_suanjiayun_gpu("NVIDIA GeForce RTX 4090D") == "RTX 4090D"
    assert normalize_suanjiayun_gpu("NVIDIA L40S") == "L40S"


@pytest.mark.asyncio
async def test_suanjiayun_adapter_caches_catalog_strips_auth_and_merges_pools() -> None:
    now = NOW
    area_calls: list[str] = []
    realtime_calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://suanjiayun.com/seed":
            return httpx.Response(
                200, headers={"Set-Cookie": "Suanjia-Token=must-not-leak; Path=/"}
            )
        assert "cookie" not in request.headers
        assert "authorization" not in request.headers
        base = str(request.url).split("?", 1)[0]
        qs = parse_qs(request.url.query.decode("utf-8"))
        if base == SUANJIAYUN_AREAS_URL:
            vt = qs["versionType"][0]
            area_calls.append(vt)
            if vt == "0":
                return httpx.Response(
                    200,
                    json=[{"id": "a0", "name": "西南A区", "con_deviceTypes": [{"id": "g0"}]}],
                )
            return httpx.Response(
                200,
                json=[{"id": "a1", "name": "西南B区", "con_deviceTypes": [{"id": "g1"}]}],
            )
        assert base == SUANJIAYUN_REALTIME_URL
        flt = json.loads(qs["filter"][0])
        realtime_calls.append(flt)
        vt_int = flt["where"]["versionType"]
        if vt_int == 0:
            return httpx.Response(
                200,
                json=[
                    {
                        **_sample_node(node_id="pro1", gpu_sum=2, gpu_used=1, version_type=0),
                        "amountPrice": 1.98,
                        "price": {"unit": "小时", "value": 1.98},
                    }
                ],
            )
        return httpx.Response(
            200,
            json=[
                {
                    **_sample_node(
                        node_id="air1",
                        area_name="西南B区",
                        gpu_name="RTX 4090D",
                        gpu_sum=2,
                        gpu_used=1,
                        version_type=1,
                    ),
                    "amountPrice": 1.14,
                    "price": {"unit": "小时", "value": 1.14},
                }
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await client.get("https://suanjiayun.com/seed")
        adapter = SuanjiayunAdapter(client, clock=lambda: now)
        page1 = await adapter.fetch_offers(default_suanjiayun_query())
        assert page1.next_page is None
        assert {o.offer_id for o in page1.offers} == {
            "suanjiayun:0:pro1:1",
            "suanjiayun:1:air1:1",
        }
        assert area_calls == ["0", "1"]

        # Within 30 minutes -> catalog cache reused, zero extra list-nodes calls.
        now = NOW + timedelta(minutes=10)
        page2 = await adapter.fetch_offers(default_suanjiayun_query(region="西南B区"))
        assert len(page2.offers) == 1
        assert page2.offers[0].region == "西南B区"
        assert area_calls == ["0", "1"]

        # Past 30 minutes -> refreshes catalog.
        now = NOW + timedelta(minutes=31)
        await adapter.fetch_offers(default_suanjiayun_query())
        assert area_calls == ["0", "1", "0", "1"]
        assert len(realtime_calls) == 6


@pytest.mark.asyncio
async def test_suanjiayun_adapter_blocks_bad_redirects_429_and_deep_json() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                302,
                headers={"Location": "https://evil.example/container/api/con_areas/list-nodes"},
            )
        )
    ) as client:
        adapter = SuanjiayunAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc:
            await adapter.fetch_offers(default_suanjiayun_query())
        assert exc.value.status_code == 200

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(429, headers={"Retry-After": "45"}))
    ) as client:
        adapter = SuanjiayunAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc429:
            await adapter.fetch_offers(default_suanjiayun_query())
        assert exc429.value.status_code == 429
        assert exc429.value.retry_after_seconds == 45

    deep_json = "[" * 35 + "1" + "]" * 35
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=deep_json))
    ) as client:
        adapter = SuanjiayunAdapter(client, clock=lambda: NOW)
        with pytest.raises(AdapterError) as exc_deep:
            await adapter.fetch_offers(default_suanjiayun_query())
        assert exc_deep.value.status_code == 200

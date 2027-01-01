"""Offline integration through the real parser, ASGI routes, queue and template builder."""

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from pydantic import SecretStr
from respx.models import Call

from gpu_radar.adapters.aigalaxy import (
    AIGALAXY_CONSOLE_URL,
    AIGALAXY_OPTIONS_URL,
    AIGALAXY_PRICEINFO_URL,
    AIGALAXY_SELECTOR_URL,
    AigalaxyAdapter,
)
from gpu_radar.adapters.autodl import (
    AUTODL_DEFAULT_APP_VERSION,
    AUTODL_MACHINE_LIST_URL,
    AUTODL_MARKET_URL,
    AUTODL_PROVIDER,
    AUTODL_REGION_LIST_URL,
    AutoDLAdapter,
    default_autodl_query,
)
from gpu_radar.adapters.compshare import COMPSHARE_API_URL, CompShareAdapter
from gpu_radar.adapters.gpuhome import (
    GPUHOME_DATACENTERS_URL,
    GPUHOME_MARKET_URL,
    GPUHOME_PRODUCTS_URL,
    GpuhomeAdapter,
)
from gpu_radar.adapters.gpushare import (
    GPUSHARE_CONSOLE_URL,
    GPUSHARE_MACHINE_LIST_URL,
    GPUSHARE_PROVIDER,
    GpushareAdapter,
    default_gpushare_query,
)
from gpu_radar.adapters.matpool import MATPOOL_MARKET_URL, MatPoolAdapter
from gpu_radar.adapters.suanjiayun import (
    SUANJIAYUN_AREAS_URL,
    SUANJIAYUN_CONSOLE_URL,
    SUANJIAYUN_REALTIME_URL,
    SuanjiayunAdapter,
)
from gpu_radar.adapters.xiangongyun import (
    XIANGONGYUN_CONSOLE_URL,
    XIANGONGYUN_LIST_URL,
    XiangongyunAdapter,
)
from gpu_radar.config import Settings
from gpu_radar.core.models import validate_deep_link
from gpu_radar.core.relay import DEFAULT_ALIAS, MemorySecretStore, RelayManager
from gpu_radar.core.scheduler import Priority, source_id
from gpu_radar.main import Runtime, create_app, create_live_app, main
from gpu_radar.notifier.desktop import DesktopToastChannel
from gpu_radar.notifier.wechat_sandbox import (
    WECHAT_CREDENTIAL_URL,
    WECHAT_TEMPLATE_SEND_URL,
    WeChatSandboxChannel,
)

NOW = datetime(2026, 12, 23, 6, 30, tzinfo=UTC)
MARKET = """<script type="application/ld+json">
{"@type":"ItemList","url":"https://matpool.com/host-market/gpu","itemListElement":[{"item":{
"name":"A30 3区","description":"显存 24GB，按小时计费",
"offers":{"price":"2.19","priceCurrency":"CNY","availability":"https://schema.org/InStock"}
}}]}</script>"""
KEYS = ("WECHAT_APP_ID", "WECHAT_APP_SECRET", "WECHAT_OPENID", "WECHAT_TEMPLATE_ID")
AUTH_HEADERS = {
    "Cookie": "sid=fixture",
    "Authorization": "Bearer fixture",
    "X-Token": "fixture",
    "X-Auth-Token": "fixture",
    "Token": "fixture",
}
PUBLIC_PRODUCTS = {
    "matpool_gpu",
    "gpuhome_gpu",
    "aigalaxy_gpu",
    "xiangongyun_gpu",
    "suanjiayun_gpu",
}

DATACENTERS = {"code": 0, "data": [{"data_center_id": 28, "data_center_name": "江苏A站"}]}


def public_payloads(galaxy_model: str, xiangong_model: str) -> dict[str, object]:
    options = {"district_selector": [{"value": "east", "label": "华东"}]}
    selector = {
        "all_gputypes": [galaxy_model],
        "gpu_resource_map": {galaxy_model: {"ValidCards": {"1": 3}, "ValidDistricts": ["east"]}},
    }
    prices = {"gpuConfigsMap": {galaxy_model: {"KvmPriceHour": "2.75"}}}
    machine = {
        "name": xiangong_model,
        "price_per_hour": 310_000_000,
        "max": 1,
        "data_center": [{"id": 1, "name": "北京"}],
    }
    return {
        AIGALAXY_OPTIONS_URL: {"status": 0, "data": options},
        AIGALAXY_SELECTOR_URL: {"status": 0, "data": selector},
        AIGALAXY_PRICEINFO_URL: {"status": 0, "data": prices},
        XIANGONGYUN_LIST_URL: {"code": 200, "data": [machine]},
    }


def mock_public_posts(
    router: respx.MockRouter, galaxy_model: str, xiangong_model: str
) -> dict[str, respx.Route]:
    payloads = public_payloads(galaxy_model, xiangong_model)

    def public_post(request: httpx.Request) -> httpx.Response:
        assert all(name not in request.headers for name in AUTH_HEADERS)
        return httpx.Response(200, json=payloads[str(request.url)])

    return {url: router.post(url).mock(side_effect=public_post) for url in payloads}


def mock_suanjiayun(
    router: respx.MockRouter, model: str = "RTX 3090"
) -> tuple[respx.Route, respx.Route]:
    area = {"id": "area1", "name": "华北"}
    catalog = [dict(area, con_deviceTypes=[{"id": "gpu1"}])]
    node: dict[str, object] = {
        "nodeId": "node1",
        "name": "offline",
        "area": area,
        "gpuType": {"id": "gpu1", "name": model, "parameter": []},
        "amountPrice": 3.5,
        "gpuSum": 1,
        "gpuUsed": 0,
        "versionType": 0,
    }

    def areas(request: httpx.Request) -> httpx.Response:
        assert all(name not in request.headers for name in AUTH_HEADERS)
        # The second catalog is empty and should never trigger a realTime call.
        return httpx.Response(200, json=catalog if request.url.params["versionType"] == "0" else [])

    def realtime(request: httpx.Request) -> httpx.Response:
        assert all(name not in request.headers for name in AUTH_HEADERS)
        return httpx.Response(200, json=[node])

    return (
        router.get(SUANJIAYUN_AREAS_URL).mock(side_effect=areas),
        router.get(SUANJIAYUN_REALTIME_URL).mock(side_effect=realtime),
    )


def gpushare_payload() -> dict[str, object]:
    machine = {
        "machineId": "offline-share",
        "regionName": "华北",
        "gpuNum": 1,
        "gpuUsed": 0,
        "isOnline": True,
        "baseInfo": {"gpuName": "RTX 5090"},
        "skuList": [{"skuName": "payg", "price": "2.50"}],
    }
    return {"status": 0, "msg": "success", "data": {"total": 1, "list": [machine]}}


def test_aigalaxy_exact_public_hosts() -> None:
    for host in ("ai-galaxy.cn", "www.ai-galaxy.cn", "gpu.ai-galaxy.com", "gpu.ai-galaxy.cn"):
        url = f"https://{host}/"
        assert validate_deep_link(url) == url
    for invalid in ("https://gpu.ai-galaxy.com.example.org/", AIGALAXY_CONSOLE_URL + "?token=x"):
        with pytest.raises(ValueError):
            validate_deep_link(invalid)


def products(model: str, cents: int) -> dict[str, object]:
    return {
        "code": 0,
        "data": [
            {
                "gpu_name": model,
                "gpu_memory": 24 * 1024**3,
                "product_skus": [
                    {
                        "gpu_sku_id": 201,
                        "datacenter_id": 28,
                        "gpu_num": 1,
                        "current_price": cents,
                        "nodes_left": 2,
                    }
                ],
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("key_count", "desktop"), [(0, True), (3, True), (4, False), (4, True)])
async def test_live_market_and_notifications(tmp_path: Path, key_count: int, desktop: bool) -> None:
    settings = Settings(
        data_dir=tmp_path, credentials={k: SecretStr("sample") for k in KEYS[:key_count]}
    )
    app = create_live_app(settings, clock=lambda: NOW)
    messages: list[bytes] = []

    def public_market(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers and "authorization" not in request.headers
        if str(request.url) == GPUHOME_DATACENTERS_URL:
            return httpx.Response(200, json=DATACENTERS)
        assert str(request.url) == GPUHOME_PRODUCTS_URL
        return httpx.Response(200, json=products("RTX 5090", 298))

    def accept_template(request: httpx.Request) -> httpx.Response:
        messages.append(request.content)
        return httpx.Response(200, json={"errcode": 0})

    with (
        respx.mock(assert_all_mocked=True, assert_all_called=True) as router,
        patch("gpu_radar.main.is_desktop_toast_supported", return_value=desktop),
        patch("gpu_radar.main.MatPoolAdapter", wraps=MatPoolAdapter) as adapter,
        patch("gpu_radar.main.WeChatSandboxChannel", wraps=WeChatSandboxChannel) as wechat,
        patch.object(DesktopToastChannel, "send", return_value=True) as toast,
    ):
        market = router.get(MATPOOL_MARKET_URL).respond(200, text=MARKET)
        centers = router.get(GPUHOME_DATACENTERS_URL).mock(side_effect=public_market)
        skus = router.get(GPUHOME_PRODUCTS_URL).mock(side_effect=public_market)
        posts = mock_public_posts(router, "A100", "RTX 4090")
        areas, realtime = mock_suanjiayun(router)
        if key_count == 4:
            router.get(WECHAT_CREDENTIAL_URL).respond(
                200, json={"access_token": "offline", "expires_in": 7200}
            )
            router.post(WECHAT_TEMPLATE_SEND_URL).mock(side_effect=accept_template)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765/api/v1/"
            ) as session,
        ):
            shared: httpx.AsyncClient = adapter.call_args.args[0]
            assert not shared.is_closed and shared.timeout == httpx.Timeout(20)
            assert market.call_count == 1 and (tmp_path / "radar.sqlite3").is_file()
            assert not (tmp_path / "mock.sqlite3").exists()
            health = (await session.get("health")).json()
            assert health["mock"] is False
            assert {p["product"]: p["status"] for p in health["providers"]} == {
                **dict.fromkeys(PUBLIC_PRODUCTS, "green"),
                "autodl": "gray",
                "gpushare": "gray",
            }
            assert centers.call_count == skus.call_count == 1
            assert areas.call_count == 2 and realtime.call_count == 1
            assert [
                c.request.url.params["versionType"] for c in cast(Sequence[Call], areas.calls)
            ] == ["0", "1"]
            assert all(route.call_count == 1 for route in posts.values())
            rows = (await session.get("offers")).json()["live"]
            assert [row["provider"] for row in rows] == [
                "matpool",
                "aigalaxy",
                "gpuhome",
                "xiangongyun",
                "suanjiayun",
            ]
            mat, galaxy, home, xiangong, suan = rows
            assert suan["deep_link"] == SUANJIAYUN_CONSOLE_URL
            assert suan["gpu_model_norm"] == "RTX 3090" and suan["available_count"] == 1
            assert (suan["access_mode"], suan["stock_level"], suan["price_level"]) == (
                "PUBLIC",
                "S3",
                "P2",
            )
            assert Decimal(suan["effective_task_cost"]) == Decimal("7.00")
            assert galaxy["deep_link"] == AIGALAXY_CONSOLE_URL
            assert galaxy["stock_level"] == "S3" and galaxy["available_count"] == 3
            assert xiangong["deep_link"] == XIANGONGYUN_CONSOLE_URL
            assert xiangong["stock_level"] == "S2" and xiangong["available_count"] is None
            for row in (galaxy, xiangong):
                assert row["access_mode"] == "PUBLIC" and row["price_level"] == "P2"
                assert datetime.fromisoformat(row["fetched_at"]) == NOW
            assert (home["access_mode"], home["stock_level"], home["price_level"]) == (
                "PUBLIC",
                "S3",
                "P2",
            )
            assert home["region"] == "江苏A站" and home["available_count"] == 2
            assert datetime.fromisoformat(home["fetched_at"]) == NOW
            assert Decimal(home["effective_task_cost"]) == Decimal("5.96")
            assert home["deal"]["current_price"] == "2.980000"
            assert mat["gpu_model_norm"] == "A30" and mat["region"] == "3区"
            assert datetime.fromisoformat(mat["fetched_at"]) == NOW
            assert Decimal(mat["effective_task_cost"]) == Decimal("4.38")
            runtime: Runtime = app.state.runtime
            response = await session.post(
                "intents",
                json={
                    "gpu_model_norm": "A30",
                    "gpu_count": 1,
                    "runtime_minutes": 120,
                    "budget_cny": "5.00",
                },
            )
            assert response.status_code == 201
            replay = await session.get("events/stream?after=0&once=true")
            assert "event: intent_hit" in replay.text
            if key_count < 4:
                assert runtime.queue is None
                wechat.assert_not_called()
                assert not messages
            else:
                assert runtime.queue is not None
                assert wechat.call_args.args[0] is shared
                async with asyncio.timeout(3):
                    await runtime.queue.drain()
                assert len(messages) == 1
                data = json.loads(messages[0])["data"]
                assert data["gpu"]["value"] == "矩池云/3区/A30 × 1"
                assert data["price"]["value"] == "预计 4.38 元"
                assert "2026-12-23 14:30:00" in data["remark"]["value"]
                cases = (
                    ("RTX 5090", "智川云/江苏A站", GPUHOME_MARKET_URL),
                    ("A100", "智星云/华东", AIGALAXY_CONSOLE_URL),
                    ("RTX 4090", "仙宫云/北京", XIANGONGYUN_CONSOLE_URL),
                    ("RTX 3090", "算家云/华北", SUANJIAYUN_CONSOLE_URL),
                )
                for model, location, url in cases:
                    response = await session.post(
                        "intents",
                        json={"gpu_model_norm": model, "gpu_count": 1, "runtime_minutes": 60},
                    )
                    assert response.status_code == 201
                    async with asyncio.timeout(3):
                        await runtime.queue.drain()
                    payload = json.loads(messages[-1])
                    assert payload["data"]["gpu"]["value"] == f"{location}/{model} × 1"
                    assert payload["url"] == url
                assert len(messages) == 5
            assert toast.await_count == (5 if desktop and key_count == 4 else 0)
        assert shared.is_closed


AUTODL_REGIONS: dict[str, object] = {
    "code": "Success",
    "data": [
        {"region_sign": "west-B", "region_name": "西北B区", "visible": "all"},
        {"region_sign": "west-X", "region_name": "西北企业区", "visible": "enterprise"},
    ],
}


def autodl_payload() -> dict[str, object]:
    machine = {
        "machine_id": "offline-5090",
        "machine_name": "a***3",
        "machine_alias": "F19机",
        "machine_source": "dfgx",
        "health_status": 0,
        "heart_status": 0,
        "on_line": 2,
        "region_name": "西北B区",
        "gpu_name": "RTX 5090",
        "gpu_number": 8,
        "gpu_memory": 32 * 1024**3,
        "gpu_used": 7,
        "gpu_idle_num": 1,
        "chip_corp": "nvidia",
        "cpu_arch": "x86",
        "cpu_per_gpu": 16,
        "mem_per_gpu": 92 * 1024**3,
        "max_instance_disk_size": 50 * 1024**3,
        "disk_type": "SSD",
        "payg": True,
        "payg_price": 2500,
        "user_visible_limit": False,
    }
    return {"code": "Success", "data": {"list": [machine]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["auth", "captcha"])
async def test_live_autodl_relay_sync_offers_circuit_break_and_revoke(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, reason: str
) -> None:
    await exercise_live_relay(tmp_path, caplog, reason, AUTODL_PROVIDER)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["auth", "captcha"])
async def test_live_gpushare_relay_sync_offers_circuit_break_and_revoke(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, reason: str
) -> None:
    await exercise_live_relay(tmp_path, caplog, reason, GPUSHARE_PROVIDER)


async def exercise_live_relay(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, reason: str, provider: str
) -> None:
    now = NOW
    caplog.set_level(logging.DEBUG)
    store = MemorySecretStore()
    settings = Settings(data_dir=tmp_path, credentials={k: SecretStr("offline") for k in KEYS})
    app = create_live_app(settings, clock=lambda: now, relay_store=store)
    autodl = provider == AUTODL_PROVIDER
    other = GPUSHARE_PROVIDER if autodl else AUTODL_PROVIDER
    source = source_id(default_autodl_query() if autodl else default_gpushare_query())
    label = "AutoDL" if autodl else "恒源云"
    console = AUTODL_MARKET_URL if autodl else GPUSHARE_CONSOLE_URL
    origin = "https://www.autodl.com" if autodl else "https://gpushare.com"
    cookie_name = "sid" if autodl else "gpu_share_token"
    domain = "www.autodl.com" if autodl else ".gpushare.com"
    cookie_value = f"offline-{provider}-cookie-marker"
    sync_path = "auth/sync"

    async def check_status(
        client: httpx.AsyncClient, status: str, health: str, failure: str | None = None
    ) -> None:
        providers = (await client.get("auth/status")).json()["providers"]
        (item,) = [p for p in providers if p["provider"] == provider]
        assert item["adapter_mounted"] and item["account_alias"] == DEFAULT_ALIAS
        assert item["configured"] is (status != "unconfigured")
        assert item["status"] == status and item["health_status"] == health
        assert item["min_interval_seconds"] == 60 and item["last_error_reason"] == failure
        assert item["cookie_count"] == int(status != "unconfigured")
        states = {p["product"]: p for p in (await client.get("health")).json()["providers"]}
        assert states[other]["status"] == "gray" and states[other]["auth_status"] == "unconfigured"
        assert states[provider]["status"] == health
        assert (
            states[provider]["auth_status"]
            == {"gray": "unconfigured", "green": "valid", "red": "invalid"}[health]
        )
        for name in PUBLIC_PRODUCTS:
            assert states[name]["status"] == "green"

    with (
        respx.mock(assert_all_mocked=True, assert_all_called=True) as router,
        patch("gpu_radar.main.is_desktop_toast_supported", return_value=True),
        patch.object(DesktopToastChannel, "send", return_value=True) as toast,
        patch("gpu_radar.main.KeyringSecretStore", side_effect=AssertionError("real vault")),
    ):
        public = [
            router.get(MATPOOL_MARKET_URL).respond(200, text=MARKET),
            router.get(GPUHOME_DATACENTERS_URL).respond(200, json=DATACENTERS),
            router.get(GPUHOME_PRODUCTS_URL).respond(200, json=products("A30", 298)),
            *mock_public_posts(router, "A100", "RTX 4090").values(),
            *mock_suanjiayun(router),
        ]
        if autodl:
            public.append(router.get(AUTODL_REGION_LIST_URL).respond(200, json=AUTODL_REGIONS))
            market = router.post(AUTODL_MACHINE_LIST_URL).respond(200, json=autodl_payload())
        else:
            market = router.get(GPUSHARE_MACHINE_LIST_URL).respond(200, json=gpushare_payload())
        router.get(WECHAT_CREDENTIAL_URL).respond(200, json={"access_token": "offline"})
        wechat = router.post(WECHAT_TEMPLATE_SEND_URL).respond(200, json={"errcode": 0})
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765/api/v1/"
            ) as client,
        ):
            runtime: Runtime = app.state.runtime
            assert runtime.queue and runtime.relay.manager.store is store
            await check_status(client, "unconfigured", "gray")
            assert len((await client.get("offers")).json()["live"]) == 5
            assert not market.called
            assert not any(
                call.request.url.host in {"api.gpushare.com", "www.autodl.com", "autodl.com"}
                for call in cast(Sequence[Call], router.calls)
            )
            pairing = (await client.post("auth/pairing-token", json={"rotate": False})).json()
            async with asyncio.timeout(1):
                synced = await client.post(
                    sync_path,
                    headers={
                        "Origin": "chrome-extension://" + "a" * 32,
                        "Sec-Fetch-Site": "cross-site",
                        "X-Radar-Relay-Token": pairing["token"],
                    },
                    json={
                        "provider": provider,
                        "source_origin": origin,
                        "cookies": [{"name": cookie_name, "domain": domain, "value": cookie_value}],
                    },
                )
            assert synced.status_code == 200 and synced.json()["status"] == "active"
            assert synced.json()["probe_status"] == "published" and market.call_count == 1
            await check_status(client, "active", "green")
            ranked = (await client.get("offers?runtime_minutes=120")).json()["live"]
            assert [(r["provider"], Decimal(r["effective_task_cost"])) for r in ranked] == [
                ("matpool", Decimal("4.38")),
                (provider, Decimal("5.00")),
                ("aigalaxy", Decimal("5.50")),
                ("gpuhome", Decimal("5.96")),
                ("xiangongyun", Decimal("6.20")),
                ("suanjiayun", Decimal("7.00")),
            ]
            row = ranked[1]
            assert row["region"] == ("西北B区" if autodl else "华北")
            assert (row["stock_level"], row["price_level"]) == ("S3", "P2")
            assert row["gpu_model_norm"] == "RTX 5090" and row["access_mode"] == "AUTH_READONLY"
            assert row["source"] == source and row["deep_link"] == console
            assert (
                await client.post(
                    "intents",
                    json={"gpu_model_norm": "RTX 5090", "gpu_count": 1, "runtime_minutes": 120},
                )
            ).status_code == 201
            await runtime.queue.drain()
            assert toast.await_count == wechat.call_count == 1
            assert toast.await_args is not None
            assert toast.await_args.args[0].body.startswith(f"{label}/{row['region']}/RTX 5090")
            template = json.loads(cast(Sequence[Call], wechat.calls)[0].request.content)
            assert template["data"]["gpu"]["value"].startswith(label + "/")

            now += timedelta(seconds=30)
            results = (await client.post("refresh")).json()["results"]
            (cooling,) = [r for r in results if r["source"] == source]
            assert cooling["status"] == "cooldown" and market.call_count == 1
            now = datetime.fromisoformat(cooling["retry_at"])
            assert 60 <= (now - NOW).total_seconds() <= 75
            if reason == "auth":
                market.respond(401, text="Unauthorized")
            else:
                market.respond(200, text="<html><body>请完成滑块验证 captcha</body></html>")
            results = (await client.post("refresh")).json()["results"]
            assert [r["status"] for r in results if r["source"] == source] == ["circuit_open"]
            await check_status(client, "circuit_open", "red", reason)
            assert not (await runtime.db.snapshot(source))[1]
            board = (await client.get("offers")).json()
            assert len(board["live"]) == 5 and board["reference"][0]["source"] == source
            assert board["reference"][0]["availability"] == "unknown"
            await runtime.queue.drain()
            jobs = await runtime.db.read(
                "SELECT group_name,priority,status,message FROM notifications "
                "WHERE event_id LIKE 'relay:%'"
            )
            assert len(jobs) == 2 and {j["group_name"] for j in jobs} == {"desktop", "wechat"}
            for job in jobs:
                assert job["priority"] == "P1" and job["status"] == "sent"
                msg = json.loads(job["message"])
                assert msg["title"] == "GPU Radar 登录态熔断提醒"
                assert label in msg["body"] and msg["deep_link"] == console
            now += timedelta(minutes=5)
            await client.post("refresh")
            await runtime.queue.drain()
            assert toast.await_count == wechat.call_count == 2
            assert (await client.delete(sync_path + "/" + provider)).json()["revoked"]
            assert runtime.relay.manager.get_credentials(provider) is None
            assert not await runtime.db.relay_sessions()
            assert not (await runtime.db.snapshot(source))[1]
            await client.post("refresh")
            await check_status(client, "unconfigured", "gray")
            assert market.call_count == 2
            for call in cast(Sequence[Call], market.calls):
                assert call.request.headers["cookie"] == f"{cookie_name}={cookie_value}"
                if autodl:
                    assert call.request.headers["appversion"] == AUTODL_DEFAULT_APP_VERSION
                    assert json.loads(call.request.content)["charge_type"] == "payg"
                else:
                    assert call.request.method == "GET"
                    assert call.request.headers["authorization"] == "Bearer " + cookie_value
            for route in public:
                assert route.called
                for call in cast(Sequence[Call], route.calls):
                    assert all(name not in call.request.headers for name in AUTH_HEADERS)
            stream = await client.get("events/stream?after=0&once=true")
            for value in (cookie_value, pairing["token"]):
                assert value not in synced.text + stream.text + caplog.text


@pytest.mark.asyncio
async def test_live_restores_both_relays_and_scopes_private_endpoints(tmp_path: Path) -> None:
    # Simulate upgrading a T2-A installation with sessions but no mounted adapters.
    store = MemorySecretStore()
    settings = Settings(data_dir=tmp_path)
    previous = create_app(settings, clock=lambda: NOW, relay_store=store)
    async with (
        previous.router.lifespan_context(previous),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=previous), base_url="http://127.0.0.1/api/v1/"
        ) as client,
    ):
        token = (await client.post("auth/pairing-token")).json()["token"]
        sync = await client.post(
            "auth/sync",
            headers={"X-Radar-Relay-Token": token},
            json={
                "provider": "autodl",
                "source_origin": "https://www.autodl.com",
                "cookies": [{"name": "sid", "domain": ".autodl.com", "value": "restored"}],
            },
        )
        assert sync.json()["status"] == "synced_standby"
        sync = await client.post(
            "auth/sync",
            headers={"X-Radar-Relay-Token": token},
            json={
                "provider": GPUSHARE_PROVIDER,
                "source_origin": "https://gpushare.com",
                "cookies": [
                    {
                        "name": "gpu_share_token",
                        "domain": ".gpushare.com",
                        "value": "restored-share",
                    }
                ],
            },
        )
        assert sync.json()["status"] == "synced_standby"

    with (
        respx.mock(assert_all_mocked=True, assert_all_called=True) as router,
        patch("gpu_radar.main.AutoDLAdapter", wraps=AutoDLAdapter) as adapter,
        patch("gpu_radar.main.RelayManager", wraps=RelayManager) as manager,
    ):
        router.get(MATPOOL_MARKET_URL).respond(200, text=MARKET)
        router.get(GPUHOME_DATACENTERS_URL).respond(200, json=DATACENTERS)
        router.get(GPUHOME_PRODUCTS_URL).respond(200, json=products("A30", 298))
        router.get(AUTODL_REGION_LIST_URL).respond(200, json=AUTODL_REGIONS)
        mock_public_posts(router, "A100", "RTX 4090")
        mock_suanjiayun(router)
        machine = router.post(AUTODL_MACHINE_LIST_URL).respond(200, json=autodl_payload())
        share = router.get(GPUSHARE_MACHINE_LIST_URL).respond(200, json=gpushare_payload())
        app = create_live_app(settings, clock=lambda: NOW, relay_store=store)
        async with app.router.lifespan_context(app):
            manager.assert_called_once_with(store)
            runtime: Runtime = app.state.runtime
            assert machine.call_count == 1
            assert (
                cast(Sequence[Call], machine.calls)[0].request.headers["cookie"] == "sid=restored"
            )
            assert share.call_count == 1
            share_headers = cast(Sequence[Call], share.calls)[0].request.headers
            assert share_headers["authorization"] == "Bearer restored-share"
            assert share_headers["cookie"] == "gpu_share_token=restored-share"
            assert {r["provider"]: r["status"] for r in await runtime.db.relay_sessions()} == {
                AUTODL_PROVIDER: "active",
                GPUSHARE_PROVIDER: "active",
            }
            shared: httpx.AsyncClient = adapter.call_args.args[0]
            # Exercise the live client's actual hook with synthetic headers, entirely offline.
            for url, allowed in (
                ("https://autodl.com/api/v1/user/machine/list", True),
                (AUTODL_MACHINE_LIST_URL + "/other", False),
                ("https://autodl.com/market/list", False),
                ("https://autodl.com.example.org/api/v1/user/machine/list", False),
                ("http://autodl.com/api/v1/user/machine/list", False),
            ):
                router.post(url).respond(204)
                sent = (await shared.post(url, headers=AUTH_HEADERS)).request.headers
                for name, value in AUTH_HEADERS.items():
                    assert sent.get(name) == (value if allowed else None)

            for url, allowed in (
                (GPUSHARE_MACHINE_LIST_URL, True),
                ("https://api.gpushare.com/app/api/other", False),
                ("https://gpushare.com/store", False),
                ("https://api.gpushare.com.example.org/app/api/market/machine/list", False),
                ("http://api.gpushare.com/app/api/market/machine/list", False),
                (SUANJIAYUN_REALTIME_URL, False),
                (SUANJIAYUN_AREAS_URL, False),
            ):
                router.get(url).respond(204)
                sent = (await shared.get(url, headers=AUTH_HEADERS)).request.headers
                for name, value in AUTH_HEADERS.items():
                    assert sent.get(name) == (value if allowed else None)


@pytest.mark.asyncio
async def test_shared_client_closed_on_startup_error(tmp_path: Path) -> None:
    app = create_live_app(Settings(data_dir=tmp_path))
    with (
        patch("gpu_radar.main.MatPoolAdapter", side_effect=RuntimeError("startup")) as adapter,
        pytest.raises(RuntimeError, match="startup"),
    ):
        async with app.router.lifespan_context(app):
            pytest.fail("Broken adapter should prevent startup")
    assert adapter.call_args.args[0].is_closed


@pytest.mark.parametrize("args", [[], ["--mock"], ["--live"]])
def test_cli_requires_explicit_live(args: list[str]) -> None:
    with (
        patch("gpu_radar.main.create_live_app") as live,
        patch("gpu_radar.main.create_mock_app") as mock,
        patch("uvicorn.run") as run,
    ):
        main(args)
        selected, unused = (live, mock) if args == ["--live"] else (mock, live)
        selected.assert_called_once_with()
        unused.assert_not_called()
        run.assert_called_once_with(
            selected.return_value, host="127.0.0.1", port=8765, access_log=False
        )


@pytest.mark.parametrize("args", [["--mock", "--live"], ["--li"]])
def test_invalid_cli_cannot_start_live(args: list[str]) -> None:
    with patch("gpu_radar.main.create_live_app") as live, pytest.raises(SystemExit):
        main(args)
    live.assert_not_called()


def dispatch_compshare(req: httpx.Request) -> httpx.Response:
    action = parse_qs(req.content.decode())["Action"][0]
    data: dict[str, dict[str, object]] = {
        "DescribeCompShareSupportZone": {"ZoneInfo": [{"Region": "r", "Zone": "z"}]},
        "DescribeAvailableCompShareInstanceTypes": {
            "AvailableInstanceTypes": [
                {
                    "Name": "A30",
                    "Zone": "z",
                    "MachineSizes": [{"Gpu": 1, "Collection": [{"Cpu": 4, "Memory": [8]}]}],
                }
            ]
        },
        "DescribeCompShareImages": {"ImageSet": [{"ImageId": "img", "Status": "Available"}]},
        "CheckCompShareResourceCapacity": {
            "Specs": [{"Gpu": 1, "Cpu": 4, "Mem": 8, "ResourceEnough": True}]
        },
        "GetCompShareInstancePrice": {
            "PriceDetails": [{"ChargeType": "Postpay", "Instance": 1, "SystemDisks": 0}]
        },
    }
    return httpx.Response(200, json={"RetCode": 0, **data[action]})


@pytest.mark.parametrize("alias", [None, "", "  ", "acct-a", "X_1.a:b-0", "a" * 64])
def test_compshare_alias_defaults_and_valid_values(tmp_path: Path, alias: str | None) -> None:
    env = {} if alias is None else {"COMPSHARE_ACCOUNT_ALIAS": alias}
    settings = Settings.from_env(code_dir=tmp_path / "code", environ=env)
    expected = alias if alias and alias.strip() else "compshare-default"
    assert settings.compshare_account_alias == expected


@pytest.mark.parametrize(
    "alias",
    ["public", "bad/name", " acct-a", "a" * 65, "test-public", "test-private", "test-wechat"],
)
def test_compshare_alias_rejects_unsafe_input(tmp_path: Path, alias: str) -> None:
    with pytest.raises(ValueError) as caught:
        Settings.from_env(
            code_dir=tmp_path / "code",
            environ={
                "COMPSHARE_ACCOUNT_ALIAS": alias,
                "COMPSHARE_PUBLIC_KEY": "test-public",
                "COMPSHARE_PRIVATE_KEY": "test-private",
                "WECHAT_OPENID": "test-wechat",
            },
        )
    assert "test-" not in str(caught.value)


@pytest.mark.asyncio
async def test_compshare_rotation_and_account_isolation(tmp_path: Path) -> None:
    now = NOW

    def settings(alias: str, generation: int) -> Settings:
        return Settings(
            data_dir=tmp_path,
            compshare_account_alias=alias,
            credentials={
                "COMPSHARE_PUBLIC_KEY": SecretStr(f"pub-{generation}"),
                "COMPSHARE_PRIVATE_KEY": SecretStr(f"private-{generation}"),
            },
        )

    def identity(runtime: Runtime, alias: str) -> tuple[str, str]:
        ((source, scope),) = [
            (s, k) for s, k in runtime.board.sources.items() if k.product == "compshare_gpu"
        ]
        assert scope.account_id == alias
        return source, scope.key

    with respx.mock(assert_all_mocked=True) as router:
        router.get(GPUHOME_DATACENTERS_URL).respond(200, json=DATACENTERS)
        router.get(GPUHOME_PRODUCTS_URL).respond(200, json=products("A30", 150))
        router.get(MATPOOL_MARKET_URL).respond(200, text=MARKET)
        mock_public_posts(router, "A30", "A30")
        mock_suanjiayun(router, "A30")
        comp = router.post(COMPSHARE_API_URL).mock(side_effect=dispatch_compshare)
        app = create_live_app(settings("acct-a", 1), clock=lambda: now)
        async with app.router.lifespan_context(app):
            runtime: Runtime = app.state.runtime
            source_a, key_a = identity(runtime, "acct-a")
            first = await runtime.db.market((source_a,), since=NOW)
            ((_, config),) = first.history
            assert first.history[source_a, config][0].start == NOW

        now += timedelta(seconds=10)
        app = create_live_app(settings("acct-a", 2), clock=lambda: now)
        async with app.router.lifespan_context(app):
            runtime = app.state.runtime
            assert identity(runtime, "acct-a") == (source_a, key_a)
            rotated = await runtime.db.market((source_a,), since=NOW)
            (run,) = rotated.history[source_a, config]
            assert run.start == NOW and run.end > first.history[source_a, config][0].end
            assert rotated.offers[0][3].fetched_at == now
            now += timedelta(seconds=10)
            comp.mock(side_effect=[httpx.Response(401)])
            await runtime.refresh()
            assert (await runtime.board.health.get(runtime.board.sources[source_a])).status == "red"

        cutoff = now
        now += timedelta(seconds=10)
        comp.mock(side_effect=dispatch_compshare)
        app = create_live_app(settings("acct-b", 3), clock=lambda: now)
        async with app.router.lifespan_context(app):
            runtime = app.state.runtime
            source_b, key_b = identity(runtime, "acct-b")
            assert source_b != source_a and key_b != key_a
            assert (
                await runtime.board.health.get(runtime.board.sources[source_b])
            ).status == "green"
            history = (await runtime.db.market((source_a, source_b), since=NOW)).history
            (old,) = history[source_a, config]
            ((new_source, new_config),) = [key for key in history if key[0] == source_b]
            (new,) = history[new_source, new_config]
            assert old.start == NOW and old.end == cutoff
            assert new.start == now and new.price == old.price

        calls = comp.call_count
        app = create_live_app(settings("acct-a", 2), clock=lambda: now)
        async with app.router.lifespan_context(app):
            runtime = app.state.runtime
            assert identity(runtime, "acct-a") == (source_a, key_a)
            assert (await runtime.board.health.get(runtime.board.sources[source_a])).status == "red"
            results = await runtime.refresh()
            assert any(row.source == source_a and row.status == "paused" for row in results)
            assert comp.call_count == calls
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
            ) as client:
                path = "/api/v1/health/probe"
                refused = await client.post(
                    path, json={"source": source_a, "credentials_updated": False}
                )
                assert refused.status_code == 409 and comp.call_count == calls
                recovered = await client.post(
                    path, json={"source": source_a, "credentials_updated": True}
                )
                assert recovered.status_code == 200 and recovered.json()["status"] == "published"
                assert comp.call_count > calls
                assert (
                    await runtime.board.health.get(runtime.board.sources[source_a])
                ).status == "green"


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_live_six_sources_recover_without_reopening_relay(
    tmp_path: Path, restart: bool, legacy: bool
) -> None:
    now = NOW
    settings = Settings(
        data_dir=tmp_path,
        credentials={
            key: SecretStr("offline") for key in ("COMPSHARE_PUBLIC_KEY", "COMPSHARE_PRIVATE_KEY")
        },
    )
    store = MemorySecretStore()
    app = create_live_app(settings, clock=lambda: now, relay_store=store)
    base = "http://127.0.0.1:8765/api/v1/"
    t1 = PUBLIC_PRODUCTS | {"compshare_gpu"}

    async def check_recovery(client: httpx.AsyncClient) -> None:
        states = {p["product"]: p for p in (await client.get("health")).json()["providers"]}
        for name in t1:
            assert states[name]["status"] == "green"
            assert states[name]["consecutive_failures"] == 0 and states[name]["retry_at"] is None
            assert not {"last_failure", "manual_only", "server_retry_at"}.intersection(states[name])
        assert len((await client.get("offers")).json()["live"]) == 6
        assert states[GPUSHARE_PROVIDER]["status"] == "red"
        assert states[GPUSHARE_PROVIDER]["auth_status"] == "invalid"
        relay = (await client.get("auth/status")).json()["providers"]
        assert (
            next(p for p in relay if p["provider"] == GPUSHARE_PROVIDER)["status"] == "circuit_open"
        )

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        relay_market = router.get(GPUSHARE_MACHINE_LIST_URL).respond(401)
        offline = router.route(url__regex=r"^https://").mock(side_effect=httpx.ConnectError)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client,
        ):
            runtime: Runtime = app.state.runtime
            token = (await client.post("auth/pairing-token")).json()["token"]
            sync = await client.post(
                "auth/sync",
                headers={"X-Radar-Relay-Token": token},
                json={
                    "provider": GPUSHARE_PROVIDER,
                    "source_origin": "https://gpushare.com",
                    "cookies": [
                        {"name": "gpu_share_token", "domain": ".gpushare.com", "value": "offline"}
                    ],
                },
            )
            assert sync.json()["status"] == "circuit_open" and relay_market.call_count == 1
            # Startup counted as the first failure. Age the relay beyond its own cooldown.
            for seconds in (80, 10):
                now += timedelta(seconds=seconds)
                await runtime.refresh(Priority.SCAN)
            states = {p["product"]: p for p in (await client.get("health")).json()["providers"]}
            for name in t1:
                assert states[name]["status"] == "red" and states[name]["consecutive_failures"] == 3
                assert datetime.fromisoformat(states[name]["retry_at"]) > now
                assert states[name]["schema_error_count"] == states[name]["rate_limit_count"] == 0
            if legacy:
                await runtime.db.transaction(
                    (
                        "UPDATE provider_health SET payload=json_remove(payload,"
                        "'$.last_failure','$.manual_only','$.server_retry_at')",
                        (),
                    )
                )
            before = offline.call_count
            assert [r.status for r in await runtime.refresh(Priority.SCAN)].count("paused") == 7
            assert offline.call_count == before and relay_market.call_count == 1
            router.clear()
            router.get(MATPOOL_MARKET_URL).respond(200, text=MARKET)
            router.get(GPUHOME_DATACENTERS_URL).respond(200, json=DATACENTERS)
            router.get(GPUHOME_PRODUCTS_URL).respond(200, json=products("A30", 150))
            mock_public_posts(router, "A30", "A30")
            mock_suanjiayun(router, "A30")
            router.post(COMPSHARE_API_URL).mock(side_effect=dispatch_compshare)
            forbidden = router.get(GPUSHARE_MACHINE_LIST_URL).respond(200, json=gpushare_payload())
            if not restart:
                results = (await client.post("refresh")).json()["results"]
                assert [r["status"] for r in results].count("published") == 6
                await check_recovery(client)
        if restart:
            reopened = create_live_app(settings, clock=lambda: now, relay_store=store)
            async with (
                reopened.router.lifespan_context(reopened),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=reopened), base_url=base
                ) as client,
            ):
                await check_recovery(client)
        assert not forbidden.called


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_status", [502, 429])
@pytest.mark.parametrize(
    "failed", ["matpool", "gpuhome", "aigalaxy", "xiangongyun", "suanjiayun", "compshare"]
)
async def test_six_market_wiring_and_failure_isolation(
    tmp_path: Path, failed: str, failure_status: int
) -> None:
    settings = Settings(
        data_dir=tmp_path,
        credentials={
            key: SecretStr("offline")
            for key in (*KEYS, "COMPSHARE_PUBLIC_KEY", "COMPSHARE_PRIVATE_KEY")
        },
    )
    app = create_live_app(settings, clock=lambda: NOW)
    sent: list[bytes] = []

    def deliver(req: httpx.Request) -> httpx.Response:
        sent.append(req.content)
        return httpx.Response(200, json={"errcode": 0})

    with (
        respx.mock(assert_all_mocked=True, assert_all_called=True) as router,
        patch("gpu_radar.main.MatPoolAdapter", wraps=MatPoolAdapter) as mat,
        patch("gpu_radar.main.GpuhomeAdapter", wraps=GpuhomeAdapter) as home,
        patch("gpu_radar.main.AigalaxyAdapter", wraps=AigalaxyAdapter) as galaxy,
        patch("gpu_radar.main.XiangongyunAdapter", wraps=XiangongyunAdapter) as xiangong,
        patch("gpu_radar.main.SuanjiayunAdapter", wraps=SuanjiayunAdapter) as suan,
        patch("gpu_radar.main.GpushareAdapter", wraps=GpushareAdapter) as gpushare,
        patch("gpu_radar.main.CompShareAdapter", wraps=CompShareAdapter) as comp,
        patch("gpu_radar.main.is_desktop_toast_supported", return_value=False),
    ):
        router.get(GPUHOME_DATACENTERS_URL).respond(200, json=DATACENTERS)
        posts = mock_public_posts(router, "A30", "A30")
        _, realtime = mock_suanjiayun(router, "A30")
        routes = {
            "matpool": router.get(MATPOOL_MARKET_URL).respond(200, text=MARKET),
            "gpuhome": router.get(GPUHOME_PRODUCTS_URL).respond(200, json=products("A30", 150)),
            "aigalaxy": posts[AIGALAXY_SELECTOR_URL],
            "xiangongyun": posts[XIANGONGYUN_LIST_URL],
            "suanjiayun": realtime,
            "compshare": router.post(COMPSHARE_API_URL).mock(side_effect=dispatch_compshare),
        }
        router.get(WECHAT_CREDENTIAL_URL).respond(200, json={"access_token": "fake"})
        router.post(WECHAT_TEMPLATE_SEND_URL).mock(side_effect=deliver)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
            ) as client,
        ):
            shared: httpx.AsyncClient = mat.call_args.args[0]
            for adapter in (home, galaxy, xiangong, suan, comp, gpushare):
                assert adapter.call_args.args[0] is shared
            assert not shared.is_closed
            rows = (await client.get("offers")).json()["live"]
            assert all(r["gpu_model_norm"] == "A30" and r["gpu_count"] == 1 for r in rows)
            assert [(r["provider"], Decimal(r["effective_task_cost"])) for r in rows] == [
                ("compshare", Decimal("2.00")),
                ("gpuhome", Decimal("3.00")),
                ("matpool", Decimal("4.38")),
                ("aigalaxy", Decimal("5.50")),
                ("xiangongyun", Decimal("6.20")),
                ("suanjiayun", Decimal("7.00")),
            ]
            assert "仅计实例和系统盘" in rows[0]["disk_note"]
            assert (
                await client.post(
                    "intents", json={"gpu_model_norm": "A30", "gpu_count": 1, "runtime_minutes": 60}
                )
            ).status_code == 201
            await app.state.runtime.queue.drain()
            assert len(sent) == 1 and "优云智算" in json.loads(sent[0])["data"]["gpu"]["value"]

            route = routes[failed]
            before = route.call_count
            route.mock(side_effect=[httpx.Response(failure_status, headers={"Retry-After": "60"})])
            assert (await client.post("refresh")).status_code == 200
            assert route.call_count == before + 1
            providers = (await client.get("health")).json()["providers"]
            states = {p["product"]: p for p in providers}
            for name in routes:
                state = states[f"{name}_gpu"]
                assert state["status"] == ("yellow" if name == failed else "green")
                assert state["rate_limit_count"] == int(name == failed and failure_status == 429)
            data = (await client.get("offers")).json()
            healthy = [row for row in rows if row["provider"] != failed]
            for new, old in zip(data["live"], healthy, strict=True):
                assert new["provider"] == old["provider"]
                assert new["version"] > old["version"]
            (stale,) = data["reference"]
            assert stale["provider"] == failed and stale["availability"] == "unknown"
            assert "query_unknown" in stale["reasons"] and stale["deal"]["current_price"] is None
        assert shared.is_closed


@pytest.mark.asyncio
async def test_public_redirects_and_refresh_keep_private_sessions(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=tmp_path,
        credentials={
            key: SecretStr("offline")
            for key in (*KEYS, "COMPSHARE_PUBLIC_KEY", "COMPSHARE_PRIVATE_KEY")
        },
    )
    app = create_live_app(cfg, clock=lambda: NOW)
    payloads = public_payloads("A30", "A30")
    payloads[GPUHOME_DATACENTERS_URL] = DATACENTERS
    payloads[GPUHOME_PRODUCTS_URL] = products("A30", 150)
    counts: dict[str, int] = {}
    second_round = asyncio.Event()
    private_quote = asyncio.Event()
    delivered = asyncio.Event()
    fake_receipt = {"access_token": "offline-token"}

    async def public(request: httpx.Request) -> httpx.Response:
        assert all(name not in request.headers for name in AUTH_HEADERS)
        url = str(request.url)
        counts[url] = counts.get(url, 0) + 1
        if counts[url] == 1:
            return httpx.Response(
                307, headers={"Location": url, "Set-Cookie": "redirect=sample; Path=/; Secure"}
            )
        headers = {"Set-Cookie": "public=sample; Path=/; Secure"}
        if url == MATPOOL_MARKET_URL:
            if counts[url] == 3:
                second_round.set()
                await private_quote.wait()
                await delivered.wait()
            return httpx.Response(200, text=MARKET, headers=headers)
        return httpx.Response(200, json=payloads[url], headers=headers)

    def private(request: httpx.Request) -> httpx.Response:
        if request.url.host == httpx.URL(COMPSHARE_API_URL).host:
            if second_round.is_set():
                assert request.headers["authorization"] == "Bearer offline"
                assert "private=comp" in request.headers["cookie"]
                private_quote.set()
            result = dispatch_compshare(request)
            result.headers["Set-Cookie"] = "private=comp; Path=/; Secure"
            return result
        assert request.headers["authorization"] == "Bearer offline"
        if request.method == "GET":
            return httpx.Response(
                200,
                json=fake_receipt,
                headers={"Set-Cookie": "private=wechat; Path=/; Secure"},
            )
        assert "private=wechat" in request.headers["cookie"]
        assert request.url.params["access_token"] == fake_receipt["access_token"]
        assert "优云智算" in json.loads(request.content)["data"]["gpu"]["value"]
        delivered.set()
        return httpx.Response(200, json={"errcode": 0})

    async def ambient_headers(request: httpx.Request) -> None:
        # Simulate a client-level credential added after the adapters built their requests.
        if request.url.host == "suanjiayun.com":
            request.headers.update(AUTH_HEADERS)
            return
        request.headers["Authorization"] = "Bearer offline"
        if str(request.url) in counts:
            request.headers["Cookie"] = "ambient=sample"

    with (
        respx.mock(assert_all_mocked=True, assert_all_called=True) as router,
        patch("gpu_radar.main.is_desktop_toast_supported", return_value=False),
        patch("gpu_radar.main.MatPoolAdapter", wraps=MatPoolAdapter) as mat,
    ):
        for url in (MATPOOL_MARKET_URL, GPUHOME_DATACENTERS_URL, GPUHOME_PRODUCTS_URL):
            router.get(url).mock(side_effect=public)
        areas, realtime = mock_suanjiayun(router, "A30")
        for url in (
            AIGALAXY_OPTIONS_URL,
            AIGALAXY_SELECTOR_URL,
            AIGALAXY_PRICEINFO_URL,
            XIANGONGYUN_LIST_URL,
        ):
            router.post(url).mock(side_effect=public)
        router.post(COMPSHARE_API_URL).mock(side_effect=private)
        router.get(WECHAT_CREDENTIAL_URL).mock(side_effect=private)
        send = router.post(WECHAT_TEMPLATE_SEND_URL).mock(side_effect=private)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
            ) as session,
        ):
            shared: httpx.AsyncClient = mat.call_args.args[0]
            assert len((await session.get("offers")).json()["live"]) == 6
            assert len(counts) == 7 and set(counts.values()) == {2}
            assert areas.call_count == 2 and realtime.call_count == 1
            shared.event_hooks["request"].insert(0, ambient_headers)
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                refresh = tasks.create_task(session.post("refresh"))
                await second_round.wait()
                response = await session.post(
                    "intents", json={"gpu_model_norm": "A30", "gpu_count": 1, "runtime_minutes": 60}
                )
                assert response.status_code == 201
            results = refresh.result().json()["results"]
            relays = {source_id(default_autodl_query()), source_id(default_gpushare_query())}
            assert {r["source"] for r in results if r["status"] == "unconfigured"} == relays
            assert [r["status"] for r in results if r["source"] not in relays] == ["published"] * 6
            assert send.call_count == 1 and private_quote.is_set() and delivered.is_set()
            assert areas.call_count == 2 and realtime.call_count == 2
            for url in (
                MATPOOL_MARKET_URL,
                GPUHOME_PRODUCTS_URL,
                AIGALAXY_SELECTOR_URL,
                AIGALAXY_PRICEINFO_URL,
                XIANGONGYUN_LIST_URL,
            ):
                assert counts[url] == 3
        assert shared.is_closed

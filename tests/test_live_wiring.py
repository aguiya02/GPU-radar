"""Offline integration through the real parser, ASGI routes, queue and template builder."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from pydantic import SecretStr

from gpu_radar.adapters.aigalaxy import (
    AIGALAXY_CONSOLE_URL,
    AIGALAXY_OPTIONS_URL,
    AIGALAXY_PRICEINFO_URL,
    AIGALAXY_SELECTOR_URL,
    AigalaxyAdapter,
)
from gpu_radar.adapters.compshare import COMPSHARE_API_URL, CompShareAdapter
from gpu_radar.adapters.gpuhome import (
    GPUHOME_DATACENTERS_URL,
    GPUHOME_MARKET_URL,
    GPUHOME_PRODUCTS_URL,
    GpuhomeAdapter,
)
from gpu_radar.adapters.matpool import MATPOOL_MARKET_URL, MatPoolAdapter
from gpu_radar.adapters.xiangongyun import (
    XIANGONGYUN_CONSOLE_URL,
    XIANGONGYUN_LIST_URL,
    XiangongyunAdapter,
)
from gpu_radar.config import Settings
from gpu_radar.core.models import validate_deep_link
from gpu_radar.main import Runtime, create_live_app, main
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
        assert "cookie" not in request.headers and "authorization" not in request.headers
        return httpx.Response(200, json=payloads[str(request.url)])

    return {url: router.post(url).mock(side_effect=public_post) for url in payloads}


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
                "matpool_gpu": "green",
                "gpuhome_gpu": "green",
                "aigalaxy_gpu": "green",
                "xiangongyun_gpu": "green",
            }
            assert centers.call_count == skus.call_count == 1
            assert all(route.call_count == 1 for route in posts.values())
            rows = (await session.get("offers")).json()["live"]
            assert [row["provider"] for row in rows] == [
                "matpool",
                "aigalaxy",
                "gpuhome",
                "xiangongyun",
            ]
            mat, galaxy, home, xiangong = rows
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
                assert len(messages) == 4
            assert toast.await_count == (4 if desktop and key_count == 4 else 0)
        assert shared.is_closed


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


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_status", [502, 429])
@pytest.mark.parametrize("failed", ["matpool", "gpuhome", "aigalaxy", "xiangongyun", "compshare"])
async def test_five_market_wiring_and_failure_isolation(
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
        patch("gpu_radar.main.CompShareAdapter", wraps=CompShareAdapter) as comp,
        patch("gpu_radar.main.is_desktop_toast_supported", return_value=False),
    ):
        router.get(GPUHOME_DATACENTERS_URL).respond(200, json=DATACENTERS)
        posts = mock_public_posts(router, "A30", "A30")
        routes = {
            "matpool": router.get(MATPOOL_MARKET_URL).respond(200, text=MARKET),
            "gpuhome": router.get(GPUHOME_PRODUCTS_URL).respond(200, json=products("A30", 150)),
            "aigalaxy": posts[AIGALAXY_SELECTOR_URL],
            "xiangongyun": posts[XIANGONGYUN_LIST_URL],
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
            for adapter in (home, galaxy, xiangong, comp):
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
        assert "cookie" not in request.headers and "authorization" not in request.headers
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
            assert len((await session.get("offers")).json()["live"]) == 5
            assert len(counts) == 7 and set(counts.values()) == {2}
            shared.event_hooks["request"].insert(0, ambient_headers)
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                refresh = tasks.create_task(session.post("refresh"))
                await second_round.wait()
                response = await session.post(
                    "intents", json={"gpu_model_norm": "A30", "gpu_count": 1, "runtime_minutes": 60}
                )
                assert response.status_code == 201
            assert [r["status"] for r in refresh.result().json()["results"]] == ["published"] * 5
            assert send.call_count == 1 and private_quote.is_set() and delivered.is_set()
            for url in (
                MATPOOL_MARKET_URL,
                GPUHOME_PRODUCTS_URL,
                AIGALAXY_SELECTOR_URL,
                AIGALAXY_PRICEINFO_URL,
                XIANGONGYUN_LIST_URL,
            ):
                assert counts[url] == 3
        assert shared.is_closed

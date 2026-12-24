import asyncio
import json
import sqlite3
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio

from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery
from gpu_radar.config import Settings
from gpu_radar.main import MOCK_QUERY, MockAdapter, Runtime, create_app
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification, NotificationChannel
from gpu_radar.notifier.desktop import DesktopToastChannel
from gpu_radar.notifier.queue import Limit, NotificationQueue

API = "/api/v1"
INTENT = {
    "intent_id": "demo",
    "gpu_model_norm": "RTX4090",
    "gpu_count": 1,
    "runtime_minutes": 120,
    "budget_cny": "4.00",
}


@pytest_asyncio.fixture
async def client(tmp_path: Path) -> AsyncGenerator[httpx.AsyncClient]:
    app = create_app(Settings(data_dir=tmp_path), mock=True)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as session:
            yield session


@pytest.mark.asyncio
async def test_sections_and_filters(client: httpx.AsyncClient) -> None:
    assert (await client.get("/")).status_code == 200
    data = (await client.get(API + "/offers")).json()
    assert [r["offer_id"] for r in data["live"]] == ["B", "A"]
    assert [Decimal(r["effective_task_cost"]) for r in data["live"]] == [Decimal(4), Decimal(5)]
    assert data["unranked"][0]["effective_task_cost"] is None
    assert data["reference"][0]["price_level"] == "P0"
    data = (
        await client.get(API + "/offers?gpu_count=1&max_cost=4&gpu_model=rtx4090&section=live")
    ).json()
    assert len(data["live"]) == 1 and not data["reference"] and not data["unranked"]
    assert not (await client.get(API + "/offers?gpu_count=2")).json()["live"]
    health = (await client.get(API + "/health")).json()
    assert health["mode"] == "watch" and health["mock"]
    assert health["providers"][0]["status"] == "green"
    update = (await client.post(API + "/refresh")).json()["results"][0]
    assert update["version"] == 2 and update["status"] == "published"


@pytest.mark.asyncio
async def test_intent_crud_and_event_replay(client: httpx.AsyncClient) -> None:
    path = API + "/intents"
    assert (await client.post(path, json=INTENT)).status_code == 201
    assert (await client.post(path, json=INTENT)).status_code == 409
    assert (await client.get(path)).json()[0]["intent_id"] == "demo"
    await client.post(API + "/refresh")
    response = await client.get(API + "/events/stream?after=0&once=true")
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text.count("event: intent_hit") == 1
    for kind in ("snapshot", "heartbeat", "health"):
        assert f"event: {kind}" in response.text
    assert "event: intent_hit" not in (await client.get(API + "/events/stream?once=true")).text
    update = await client.patch(path + "/demo", json={"budget_cny": None, "enabled": False})
    assert update.json()["budget_cny"] is None and update.json()["enabled"] is False
    assert (await client.patch(path + "/demo", json={"gpu_count": None})).status_code == 422
    assert (await client.delete(path + "/demo")).status_code == 204
    assert (await client.delete(path + "/demo")).status_code == 404
    assert (await client.get(path)).json() == []


@pytest.mark.asyncio
async def test_reject_and_redact(client: httpx.AsyncClient) -> None:
    for query in (
        "runtime_minutes=0",
        "max_cost=-1",
        "max_cost=NaN",
        "section=secret",
        "other=secret",
    ):
        rejected = await client.get(API + "/offers?" + query)
        assert rejected.status_code == 422 and "secret" not in rejected.text
    rejected = await client.post(API + "/intents", json={**INTENT, "token": "private-value"})
    assert rejected.status_code == 422 and "private-value" not in rejected.text
    auth = await client.post(API + "/auth/sync", json={"token": "private-value"})
    assert auth.status_code == 501 and "private-value" not in auth.text
    assert (await client.get(API + "/events/stream?after=0&once=true")).text.find(
        "private-value"
    ) == -1


@pytest.mark.asyncio
async def test_loopback_only_and_expiry(tmp_path: Path) -> None:
    now = datetime(2026, 12, 23, tzinfo=UTC)
    app = create_app(Settings(data_dir=tmp_path), mock=True, clock=lambda: now)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 3456))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            assert (await client.post(API + "/auth/sync")).status_code == 403
            now += timedelta(minutes=5)
            assert not (await client.get(API + "/offers")).json()["live"]
            assert (await client.get(API + "/health")).json()["providers"][0]["status"] == "yellow"


class Sink(NotificationChannel):
    @property
    def group(self) -> DeliveryGroup:
        return DeliveryGroup.WECHAT

    @property
    def channel(self) -> str:
        return "test"

    def __init__(self) -> None:
        self.delivered = asyncio.Event()
        self.calls = 0

    async def send(self, message: Notification) -> bool:
        self.calls += 1
        self.delivered.set()
        return True


@pytest.mark.asyncio
async def test_match_through_queue_and_restart(tmp_path: Path) -> None:
    sink = Sink()
    for initial in (True, False):
        app = create_app(
            Settings(data_dir=tmp_path),
            mock=True,
            delivery_plan=DeliveryPlan(desktop=None, wechat_primary=sink),
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1"
            ) as client:
                if initial:
                    assert (await client.post(API + "/intents", json=INTENT)).status_code == 201
                    await asyncio.wait_for(sink.delivered.wait(), 3)
                else:
                    assert len((await client.get(API + "/intents")).json()) == 1
                await client.post(API + "/refresh")
    assert sink.calls == 1


@pytest.mark.asyncio
async def test_local_origins_and_request_limits(client: httpx.AsyncClient) -> None:
    path = API + "/intents"
    for headers in (
        {"origin": "null"},
        {"referer": "http://example.invalid/"},
        {"origin": "http://localhost"},
        {"sec-fetch-site": "cross-site"},
    ):
        assert (await client.post(path, json=INTENT, headers=headers)).status_code == 403
        assert (await client.post(API + "/refresh", headers=headers)).status_code == 403
    assert (await client.get(path, headers={"Host": "example.invalid"})).status_code == 400
    assert (await client.post(path, content=b"x" * 16385)).status_code == 413
    for raw in (
        {"gpu_count": 1025},
        {"gpu_model_norm": "z" * 97},
        {"budget_cny": "1000000000001"},
        {"budget_cny": "0.0000001"},
        {"runtime_minutes": 525601},
    ):
        assert (await client.post(path, json={**INTENT, **raw})).status_code == 422
    assert (await client.get(path)).json() == []
    assert (
        await client.post(path, json=INTENT, headers={"Origin": "http://127.0.0.1"})
    ).status_code == 201
    assert (
        await client.patch(path + "/demo", json={"enabled": False}, headers={"origin": "null"})
    ).status_code == 403
    assert (await client.delete(path + "/demo", headers={"origin": "null"})).status_code == 403
    assert (await client.get(API + "/offers?max_cost=1e20")).status_code == 422
    assert (await client.get(API + "/offers?gpu_count=1025")).status_code == 422


@pytest.mark.asyncio
async def test_protected_probe_and_background(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, tzinfo=UTC)

    class Flaky(MockAdapter):
        calls = 0

        async def fetch_offers(self, query: OfferQuery) -> OfferPage:
            self.calls += 1
            if self.calls == 1:
                raise AdapterError(status_code=401)
            return await super().fetch_offers(query)

    adapter = Flaky(lambda: now)
    app = create_app(Settings(data_dir=tmp_path), adapters={MOCK_QUERY: adapter}, clock=lambda: now)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
        ) as session,
    ):
        health = (await session.get("health")).json()
        provider = health["providers"][0]
        assert provider["status"] == "red" and not health["degraded"]
        body = {"source": provider["source"]}
        assert (await session.post("health/probe", json=body)).status_code == 409
        body["credentials_updated"] = True
        assert (await session.post("health/probe", json=body)).json()["status"] == "backoff"
        assert adapter.calls == 1
        now += timedelta(minutes=1)
        assert (
            await session.post("health/probe", json=body, headers={"Origin": "null"})
        ).status_code == 403
        assert (await session.post("health/probe", json=body)).json()["status"] == "published"
        assert (await session.get("health")).json()["providers"][0]["status"] == "green"
        assert (
            await session.post("health/probe", json=body)
        ).status_code == 409 and adapter.calls == 2
        runtime: Runtime = app.state.runtime
        runtime.poll_error = True
        health = (await session.get("health")).json()
        assert health["degraded"] and health["background"]["poll"] == "degraded"


@pytest.mark.asyncio
async def test_total_overflow_isolated(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, tzinfo=UTC)

    class Large(MockAdapter):
        async def fetch_offers(self, query: OfferQuery) -> OfferPage:
            entries = (await super().fetch_offers(query)).offers
            huge = entries[0].model_copy(update={"raw_price": Decimal("10000000000")})
            return OfferPage(offers=(huge, entries[1]))

    app = create_app(
        Settings(data_dir=tmp_path), adapters={MOCK_QUERY: Large(lambda: now)}, clock=lambda: now
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
        ) as session,
    ):
        data = (await session.get("offers?runtime_minutes=525600")).json()
        assert data["unranked"][0]["missing"] == ["amount_range"]
        assert [r["offer_id"] for r in data["live"]] == ["B"]
        res = await session.post(
            "intents", json={**INTENT, "budget_cny": None, "runtime_minutes": 525600}
        )
        assert res.status_code == 201
        assert (await session.post("refresh")).status_code == 200


@pytest.mark.asyncio
async def test_pending_revision_and_unknown_recovery(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, tzinfo=UTC)
    received: list[str] = []

    class Recorder(Sink):
        async def send(self, message: Notification) -> bool:
            received.append(message.body)
            return True

    plan = DeliveryPlan(desktop=None, wechat_primary=Recorder())
    app = create_app(Settings(data_dir=tmp_path), mock=True, clock=lambda: now, delivery_plan=plan)
    with patch.object(NotificationQueue, "start", new_callable=AsyncMock):
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
            ) as session,
        ):
            runtime: Runtime = app.state.runtime
            q = runtime.queue
            assert q is not None
            assert (await session.post("intents", json=INTENT)).status_code == 201
            assert (
                await session.patch("intents/demo", json={"runtime_minutes": 60})
            ).status_code == 200
            rows = await runtime.db.read(
                "SELECT payload FROM events WHERE kind='intent_hit' ORDER BY seq"
            )
            assert [json.loads(row[0])["revision"] for row in rows] == [1, 2]
            assert json.loads(rows[1][0])["cost_micro"] == 2200000
            assert json.loads(rows[1][0])["target"]
            await runtime.db.transaction(("UPDATE snapshots SET valid=0", ()))
            await q.drain()
            assert not received
            assert await runtime.db.read("SELECT 1 FROM notifications WHERE status='pending'")
            now += timedelta(seconds=4)
            await runtime.refresh()
            await q.drain()
            assert len(received) == 1 and "预计 2.2 元" in received[0]
            await session.patch("intents/demo", json={"runtime_minutes": 120})
            await q.drain()
            assert len(received) == 1
            replay = await session.get("events/stream?after=0&once=true")
            assert '"replay": true' in replay.text


@pytest.mark.asyncio
async def test_late_delivery_plan_and_ambiguous_restart(tmp_path: Path) -> None:
    sink = Sink()

    class Ambiguous(Sink):
        async def send(self, message: Notification) -> bool:
            sink.calls += 1
            raise TimeoutError

    plan = DeliveryPlan(desktop=None, wechat_primary=Ambiguous())
    for idx in range(3):
        app = create_app(
            Settings(data_dir=tmp_path), mock=True, delivery_plan=plan if idx else None
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
            ) as session,
        ):
            if idx == 0:
                assert (await session.post("intents", json=INTENT)).status_code == 201
            else:
                await app.state.runtime.queue.drain()
                assert sink.calls == 1
                await session.patch("intents/demo", json={"runtime_minutes": 60})
                await app.state.runtime.queue.drain()
                assert sink.calls == 1


@pytest.mark.asyncio
async def test_reprice_rebuilds_only_unaccepted_group(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, tzinfo=UTC)
    sent: list[str] = []
    desktop: list[str] = []

    class Reprice(MockAdapter):
        price = "1.80"

        async def fetch_offers(self, query: OfferQuery) -> OfferPage:
            best = (await super().fetch_offers(query)).offers[1]
            return OfferPage(offers=(best.model_copy(update={"raw_price": Decimal(self.price)}),))

    class Phone(Sink):
        async def send(self, message: Notification) -> bool:
            sent.append(message.body)
            return True

    adapter = Reprice(lambda: now)
    phone = Phone()
    plan = DeliveryPlan(
        desktop=DesktopToastChannel(sender=lambda msg: desktop.append(msg.body)),
        wechat_primary=phone,
    )
    app = create_app(
        Settings(data_dir=tmp_path),
        adapters={MOCK_QUERY: adapter},
        clock=lambda: now,
        delivery_plan=plan,
        limits={"test": Limit(0)},
    )
    with patch.object(NotificationQueue, "start", new_callable=AsyncMock):
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
            ) as session,
        ):
            runtime: Runtime = app.state.runtime
            q = runtime.queue
            assert q
            assert (await session.post("intents", json=INTENT)).status_code == 201
            await q.drain()
            assert len(desktop) == 1 and not sent
            adapter.price = "1.20"
            q.limits = {}
            await runtime.refresh()
            await q.drain()
            assert len(desktop) == 1 and len(sent) == 1 and "预计 2.7 元" in sent[0]
            assert await runtime.db.read("SELECT 1 FROM notifications WHERE status='void'")


@pytest.mark.asyncio
async def test_legacy_match_upgrade_and_atomic_rollback(tmp_path: Path) -> None:
    # Minimal v0.1 state has a matches row and an event without revision or series fields.
    sink = Sink()
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, mock=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
        ) as session,
    ):
        runtime: Runtime = app.state.runtime
        assert (await session.post("intents", json=INTENT)).status_code == 201
        db = runtime.db
        item = (await db.intents())[0]
        with pytest.raises(sqlite3.IntegrityError):
            await db.save_intent(
                item.model_copy(update={"runtime_minutes": 60}),
                update=True,
                effects=(("INSERT INTO matches VALUES('demo','duplicate','none')", ()),),
            )
        assert (await db.intents())[0].runtime_minutes == 120 and await db.revision("demo") == 1
        await db.transaction(
            ("DELETE FROM intent_revisions", ()),
            (
                "UPDATE events SET payload=json_remove(payload,"
                "'$.revision','$.series_id','$.target') "
                "WHERE kind='intent_hit'",
                (),
            ),
        )
    app = create_app(
        settings, mock=True, delivery_plan=DeliveryPlan(desktop=None, wechat_primary=sink)
    )
    async with app.router.lifespan_context(app):
        await app.state.runtime.queue.drain()
        assert sink.calls == 1

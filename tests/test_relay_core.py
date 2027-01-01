"""Offline relay contracts. Never use the operator's credential vault or network."""

import asyncio
import hmac
import json
import logging
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from keyring.errors import KeyringError
from pydantic import ValidationError

from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery
from gpu_radar.config import Settings
from gpu_radar.core.models import AccessMode
from gpu_radar.core.relay import (
    DEFAULT_ALIAS,
    RELAY_PROVIDERS,
    KeyringSecretStore,
    MemorySecretStore,
    RelayManager,
    RelaySyncRequest,
    SecretStoreUnavailable,
)
from gpu_radar.core.scheduler import Priority, RelayPolicy, scope_of, source_id
from gpu_radar.db.writer import Writer, stamp
from gpu_radar.main import MOCK_QUERY, MockAdapter, Runtime, create_app
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification, NotificationChannel

API = "/api/v1/"
PAIR = API + "auth/pairing-token"
SYNC = API + "auth/sync"
STATUS = API + "auth/status"
HEADER = "X-Radar-Relay-Token"
EXT = "chrome-extension://" + "abcdefghijklmnop" * 2
COOKIE = {"name": "sid", "value": "cookie-test-marker-93", "domain": ".autodl.com"}
AUTH = {"Authorization": "Bearer header-test-marker-82"}
PAYLOAD = {
    "provider": "autodl",
    "source_origin": "https://www.autodl.com",
    "cookies": [COOKIE],
    "headers": AUTH,
}
QUERY = replace(MOCK_QUERY, product="autodl", credential_scope=DEFAULT_ALIAS)


@asynccontextmanager
async def session(app: FastAPI, ip: str = "127.0.0.1") -> AsyncGenerator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=(ip, 54321))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            yield client


def test_pairing_and_vault_round_trip() -> None:
    store = MemorySecretStore()
    manager = RelayManager(store)
    assert not manager.verify_pairing_token("")
    assert not manager.verify_pairing_token("未配置")
    assert store.get_secret("relay:pairing_token") is None
    first = manager.get_or_create_pairing_token()
    assert len(first) == 43 and manager.get_or_create_pairing_token() == first
    with patch("gpu_radar.core.relay.hmac.compare_digest", wraps=hmac.compare_digest) as compare:
        assert manager.verify_pairing_token(first)
        assert not manager.verify_pairing_token("wrong")
        assert compare.call_count == 2
    second = manager.rotate_pairing_token()
    assert manager.verify_pairing_token(second) and not manager.verify_pairing_token(first)
    request = RelaySyncRequest.model_validate(PAYLOAD)
    manager.save_credentials(request)
    restored = manager.get_credentials("autodl")
    assert (
        restored and restored.headers["authorization"].get_secret_value() == AUTH["Authorization"]
    )
    assert restored.cookies[0].value.get_secret_value() == COOKIE["value"]
    assert restored.cookies[0].path == "/"
    for value in (AUTH["Authorization"], COOKIE["value"]):
        assert value not in repr((restored, restored.cookies, request)) + restored.model_dump_json()
    assert store.get_secret("relay:session:autodl:relay-default")
    manager.delete_credentials("autodl")
    assert manager.get_credentials("autodl") is None


@pytest.mark.parametrize(
    "changes",
    [
        {"provider": "gpuhome"},
        {"account_alias": "public"},
        {"account_alias": "a/b"},
        {"account_alias": COOKIE["value"]},
        {"password": "unsupported"},
        {"cookies": [], "headers": {}},
        {"cookies": [COOKIE] * 33},
        *(
            {"source_origin": origin}
            for origin in (
                "http://autodl.com",
                "https://gpushare.com",
                "https://autodl.com.evil.example",
                "https://autodl.com:443",
                "https://autodl.com/",
                "https://autodl.com?",
                "https://autodl.com#x",
                "https://x@autodl.com",
                "https://auto\ndl.com",
            )
        ),
        *(
            {"cookies": [COOKIE | item]}
            for item in (
                {"domain": "evil.example"},
                {"domain": "..autodl.com"},
                {"name": ""},
                {"name": "a=b"},
                {"name": "a;b"},
                {"name": "x" * 129},
                {"name": "\x7f"},
                {"value": ""},
                {"value": "x" * 4097},
                {"value": "测"},
                {"value": "\n"},
                {"path": "/\r"},
                {"secure": True},
            )
        ),
        *(
            {"headers": {name: "example"}}
            for name in ("cookie", "host", "content-length", "x-other")
        ),
        {"headers": {"token": "a", "Token": "b"}},
        {"headers": {"token": "a\rb"}},
        {"headers": {"token": "x" * 4097}},
        {"headers": {"token": ""}},
    ],
)
def test_strict_payload(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError) as error:
        RelaySyncRequest.model_validate(PAYLOAD | changes)
    assert COOKIE["value"] not in str(error.value)
    assert AUTH["Authorization"] not in repr(error.value)


@pytest.mark.asyncio
async def test_http_boundary_and_no_leaks(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    app = create_app(Settings(data_dir=tmp_path), mock=True)
    async with session(app) as client:
        runtime: Runtime = app.state.runtime
        assert isinstance(runtime.relay.manager.store, MemorySecretStore)
        initial = (await client.get(STATUS)).json()
        assert initial["enabled"] and initial["keyring_available"]
        assert [p["provider"] for p in initial["providers"]] == list(RELAY_PROVIDERS)
        for p in initial["providers"]:
            assert not p["configured"] and not p["adapter_mounted"]
            assert p["status"] == "unconfigured" and p["health_status"] == "gray"
            assert p["cookie_count"] == 0 and p["header_names"] == []
            assert p["min_interval_seconds"] == 60 and p["synced_at"] is None
        for origin in (EXT, "https://evil.example", "null"):
            headers = {"Origin": origin}
            assert (await client.post(PAIR, headers=headers)).status_code == 403
            assert (await client.delete(SYNC + "/autodl", headers=headers)).status_code == 403
            assert (await client.post(API + "refresh", headers=headers)).status_code == 403
        first = await client.post(PAIR, headers={"Origin": "http://127.0.0.1:8765"})
        assert first.headers["cache-control"] == "no-store"
        assert first.json() == (await client.post(PAIR, json={"rotate": False})).json()
        current = (await client.post(PAIR, json={"rotate": True})).json()
        assert current["rotated"] is True
        for token in (first.json()["token"], "invalid", ""):
            bad = await client.post(SYNC, headers={HEADER: token}, content=b"{")
            assert bad.status_code == 401 and bad.json() == {
                "detail": "Invalid relay pairing token"
            }
        valid = {HEADER: current["token"], "Origin": EXT}
        for changes in (
            {"Origin": EXT[:-1]},
            {"Origin": EXT + "a"},
            {"Origin": EXT[:-1] + "q"},
            {"Origin": "https://evil.example"},
            {"Referer": EXT + ".bad/x"},
            {"Referer": EXT[:-1] + "a/"},
            {"Sec-Fetch-Site": "same-site"},
        ):
            assert (
                await client.post(SYNC, headers=valid | changes, json=PAYLOAD)
            ).status_code == 403
        duplicate = [*valid.items(), ("Origin", "https://evil.example")]
        assert (await client.post(SYNC, headers=duplicate, json=PAYLOAD)).status_code == 403
        assert (await client.post(SYNC, headers=valid, content=b"x" * 16385)).status_code == 413
        assert (await client.post(SYNC, headers=valid, content=b"x" * 16384)).status_code == 422
        seen: list[str] = []
        invalid_requests: tuple[dict[str, object], ...] = (
            {"cookies": [COOKIE | {"domain": "evil.example"}]},
            {"headers": {"Host": "bad"}},
            {"provider": "unknown"},
            {"cookies": [], "headers": {}},
            {"account_alias": current["token"]},
        )
        for invalid in invalid_requests:
            rejected = await client.post(SYNC, headers=valid, json=PAYLOAD | invalid)
            assert rejected.status_code == 422
            seen.append(rejected.text)
        assert not await runtime.db.relay_sessions()
        for site in ("cross-site", "same-origin", "none"):
            synced = await client.post(
                SYNC,
                headers=valid | {"Referer": EXT + "/popup.html", "Sec-Fetch-Site": site},
                json=PAYLOAD,
            )
            assert synced.status_code == 200
            reply = synced.json()
            assert reply["synced"] and reply["probe_status"] == "standby"
            assert reply["status"] == "synced_standby" and not reply["adapter_mounted"]
            seen.append(synced.text)
        status = await client.get(STATUS)
        meta = status.json()["providers"][0]
        assert meta["configured"] and meta["header_names"] == ["authorization"]
        assert meta["cookie_count"] == 1 and meta["synced_at"] == reply["synced_at"]
        assert (await client.delete(SYNC + "/unknown")).status_code == 404
        assert (await client.delete(SYNC + "/autodl?account_alias=public")).status_code == 422
        seen.extend([status.text, (await client.get(API + "events/stream?after=0&once=true")).text])
        rows = await runtime.db.relay_sessions()
        assert json.loads(rows[0]["header_names"]) == ["authorization"]
        seen.append(str(dict(rows[0])))

        def database_text() -> str:
            return "".join(
                path.read_bytes().decode("latin1")
                for path in tmp_path.glob("mock.sqlite3*")
                if path.suffix != ".lock"
            )

        seen.append(await asyncio.to_thread(database_text))
    for marker in (COOKIE["value"], AUTH["Authorization"], current["token"], first.json()["token"]):
        assert marker not in "".join(seen) + caplog.text


@pytest.mark.asyncio
async def test_store_failures_and_remote_ip(tmp_path: Path) -> None:
    store = KeyringSecretStore()
    app = create_app(Settings(data_dir=tmp_path), mock=True, relay_store=store)
    with patch("keyring.get_keyring", side_effect=KeyringError(COOKIE["value"])):
        async with session(app) as client:
            assert not (await client.get(STATUS)).json()["keyring_available"]
            for url in (PAIR, SYNC):
                result = await client.post(url, headers={HEADER: "anything"}, json={})
                assert result.status_code == 503
                assert result.json() == {"detail": "Secret store unavailable"}
            assert (await client.get(API + "offers")).json()["live"]
        async with session(app, "192.0.2.1") as client:
            for url in (SYNC, PAIR):
                assert (await client.post(url, headers={"Origin": EXT})).status_code == 403
            assert (await client.delete(SYNC + "/autodl")).status_code == 403
    with (
        patch.object(store, "is_available", return_value=True),
        patch("keyring.set_password", side_effect=KeyringError(COOKIE["value"])),
        pytest.raises(SecretStoreUnavailable) as exc,
    ):
        store.set_secret("example", COOKIE["value"])
    assert COOKIE["value"] not in str(exc.value)


class Sink(NotificationChannel):
    def __init__(self, group: DeliveryGroup) -> None:
        self._group = group
        self.received: list[Notification] = []

    @property
    def group(self) -> DeliveryGroup:
        return self._group

    @property
    def channel(self) -> str:
        return self.group.value

    async def send(self, message: Notification) -> bool:
        self.received.append(message)
        return True


class Platform(MockAdapter):
    def __init__(self, store: MemorySecretStore) -> None:
        self.now = datetime(2026, 12, 27, tzinfo=UTC)
        super().__init__(lambda: self.now)
        self.calls = 0
        self.used_headers: list[str] = []
        self.vault = RelayManager(store)
        self.failure: AdapterError | None = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        if self.failure:
            raise self.failure
        credentials = self.vault.get_credentials(query.product, query.credential_scope)
        assert credentials and credentials.cookies[0].value.get_secret_value() == COOKIE["value"]
        self.used_headers.append(credentials.headers["authorization"].get_secret_value())
        page = await super().fetch_offers(query)
        offer = page.offers[0].model_copy(
            update={
                "provider": query.product,
                "account_id": query.credential_scope,
                "access_mode": AccessMode.AUTH_READONLY,
            }
        )
        return OfferPage(offers=(offer,))


async def sync_now(client: httpx.AsyncClient) -> httpx.Response:
    token = (await client.post(PAIR)).json()["token"]
    async with asyncio.timeout(1):
        return await client.post(SYNC, headers={HEADER: token}, json=PAYLOAD)


@pytest.mark.asyncio
async def test_relay_cycle_isolated_from_five_sources(tmp_path: Path) -> None:
    store = MemorySecretStore()
    t2 = Platform(store)
    desktop, wechat = Sink(DeliveryGroup.DESKTOP), Sink(DeliveryGroup.WECHAT)
    public = {replace(MOCK_QUERY, product=f"t1-{i}"): MockAdapter(t2.clock) for i in range(5)}
    app = create_app(
        Settings(data_dir=tmp_path),
        adapters={**public, QUERY: t2},
        clock=t2.clock,
        relay_store=store,
        relay_policies={QUERY: RelayPolicy(60, 0)},
        delivery_plan=DeliveryPlan(desktop=desktop, wechat_primary=wechat),
    )
    async with session(app) as client:
        runtime: Runtime = app.state.runtime
        scheduler, db = runtime.scheduler, runtime.db
        scope = scope_of(QUERY)
        assert not t2.calls
        assert (await scheduler.refresh(QUERY)).status == "unconfigured"
        assert (await scheduler.health.get(scope)).auth_status == "unconfigured"
        assert (await sync_now(client)).json()["probe_status"] == "published"
        assert (await client.get(STATUS)).json()["providers"][0]["status"] == "active"
        assert (await scheduler.health.get(scope)).status == "green"
        assert any(
            r["provider"] == "autodl" for r in (await client.get(API + "offers")).json()["live"]
        )
        for cycle, (failure, reason) in enumerate(
            (
                (AdapterError(status_code=401), "auth"),
                (AdapterError(status_code=403), "auth"),
                (AdapterError(status_code=429, retry_after_seconds=3600), "rate_limit"),
                (AdapterError(captcha=True), "captcha"),
            ),
            1,
        ):
            before = t2.calls
            t2.now += timedelta(seconds=30)
            for priority in (Priority.MANUAL, Priority.WISHLIST, Priority.SCAN):
                result = await scheduler.refresh(QUERY, priority)
                assert result.status == "cooldown" and result.retry_at == t2.now + timedelta(
                    seconds=30
                )
            assert t2.calls == before
            t2.now += timedelta(seconds=30)
            t2.failure = failure
            batch = await runtime.refresh()
            assert [b.status for b in batch].count("published") == 5
            assert batch[-1].status == "circuit_open"
            state = await scheduler.health.get(scope)
            assert state.status == "red" and state.auth_status == "invalid"
            assert not (await db.snapshot(source_id(QUERY)))[1]
            intervals = await db.read(
                "SELECT MAX(ends_at) FROM price_intervals WHERE source=?", source_id(QUERY)
            )
            assert intervals[0][0] == stamp(t2.now)
            meta = (await client.get(STATUS)).json()["providers"][0]
            assert meta["last_error_reason"] == reason and meta["status"] == "circuit_open"
            assert meta["last_error_at"] == stamp(t2.now)
            assert runtime.queue
            await runtime.queue.drain()
            for sink in (desktop, wechat):
                assert len(sink.received) == cycle
                msg = sink.received[-1]
                assert msg.title == "GPU Radar 登录态熔断提醒"
                assert "AutoDL" in msg.body and "一键接力恢复" in msg.body
                assert msg.deep_link == RELAY_PROVIDERS["autodl"].console_url
            t2.now += timedelta(hours=2)
            assert (await scheduler.refresh(QUERY)).status == "paused"
            assert (
                await client.post(
                    API + "health/probe",
                    json={"source": source_id(QUERY), "credentials_updated": True},
                )
            ).status_code == 409
            assert t2.calls == before + 1
            assert (await sync_now(client)).json()["status"] == "circuit_open"
            await runtime.queue.drain()
            assert len(desktop.received) == len(wechat.received) == cycle
            t2.failure = None
            deferred = (await sync_now(client)).json()
            assert deferred["probe_status"] == "cooldown"
            assert deferred["last_error_reason"] == reason and t2.calls == before + 2
            t2.now = datetime.fromisoformat(deferred["retry_at"])
            assert await runtime.relay.probe_due()
            assert (await client.get(STATUS)).json()["providers"][0]["status"] == "active"
            assert (await scheduler.health.get(scope)).status == "green"
            assert (await db.relay_sessions())[0]["last_error_reason"] is None
        assert len(await db.read("SELECT 1 FROM notifications WHERE priority='P1'")) == 8
        assert await db.read(
            "SELECT 1 FROM events WHERE kind='alert' AND json_extract(payload,'$.reason')='captcha'"
        )
        assert (await client.delete(SYNC + "/autodl")).json() == {
            "revoked": True,
            "provider": "autodl",
            "account_alias": DEFAULT_ALIAS,
        }
        assert t2.vault.get_credentials("autodl") is None and not await db.relay_sessions()
        assert not (await db.snapshot(source_id(QUERY)))[1]
        health = await scheduler.health.get(scope)
        assert health.status == "gray" and health.auth_status == "unconfigured"
        assert (await scheduler.refresh(QUERY)).status == "unconfigured"
        assert (await scheduler.probe(QUERY)).status == "unconfigured"


@pytest.mark.asyncio
async def test_legacy_schema_and_repeat_start(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE providers(provider TEXT PRIMARY KEY,display_name TEXT NOT NULL);
            INSERT INTO providers VALUES('previous','kept');
        """)
    for attempt in range(2):
        async with Writer(path) as writer:
            assert (await writer.read("SELECT display_name FROM providers"))[0][0] == "kept"
            if attempt == 0:
                assert not await writer.relay_sessions()
                await writer.save_relay_session(
                    "autodl", DEFAULT_ALIAS, "https://autodl.com", 1, ("token",), datetime.now(UTC)
                )
            assert (await writer.relay_sessions())[0]["status"] == "synced_standby"


def test_policy_limits_and_inclusive_jitter() -> None:
    with pytest.raises(ValueError):
        RelayPolicy(44)
    with pytest.raises(ValueError):
        RelayPolicy(jitter_seconds=-1)
    now = datetime.now(UTC)
    with patch("gpu_radar.core.scheduler.secrets.randbelow", return_value=15) as random:
        assert RelayPolicy().next_allowed(now) == now + timedelta(seconds=60)
        random.assert_called_once_with(16)


@pytest.mark.asyncio
async def test_restart_preserves_cooldown_and_circuit(tmp_path: Path) -> None:
    store = MemorySecretStore()
    t2 = Platform(store)
    app = create_app(
        Settings(data_dir=tmp_path), adapters={QUERY: t2}, clock=t2.clock, relay_store=store
    )
    async with session(app) as client:
        assert (await sync_now(client)).json()["status"] == "active"
    t2.now += timedelta(seconds=30)
    async with session(app) as client:
        runtime: Runtime = app.state.runtime
        assert t2.calls == 1
        retry = await runtime.scheduler.refresh(QUERY)
        assert retry.status == "cooldown" and retry.retry_at
        assert 30 <= (retry.retry_at - t2.now).total_seconds() <= 45
        t2.now = retry.retry_at
        t2.failure = AdapterError(status_code=429)
        assert (await runtime.scheduler.refresh(QUERY)).status == "circuit_open"
    t2.now += timedelta(days=1)
    t2.failure = None
    async with session(app) as client:
        assert t2.calls == 2
        assert (await client.get(STATUS)).json()["providers"][0]["health_status"] == "red"
        assert (await sync_now(client)).json()["status"] == "active"
    store.delete_secret("relay:session:autodl:relay-default")
    async with session(app) as client:
        assert t2.calls == 3
        meta = (await client.get(STATUS)).json()["providers"][0]
        assert not meta["configured"] and meta["status"] == "unconfigured"
        assert not (await client.get(API + "offers")).json()["live"]


@pytest.mark.asyncio
async def test_revoke_cancels_inflight_read_and_isolates_aliases(tmp_path: Path) -> None:
    store = MemorySecretStore()
    t2 = Platform(store)
    app = create_app(
        Settings(data_dir=tmp_path), adapters={QUERY: t2}, clock=t2.clock, relay_store=store
    )
    async with session(app) as client:
        runtime: Runtime = app.state.runtime
        assert (await sync_now(client)).json()["status"] == "active"
        token = (await client.post(PAIR)).json()["token"]
        extra = await client.post(
            SYNC, headers={HEADER: token}, json=PAYLOAD | {"account_alias": "second"}
        )
        assert extra.json()["status"] == "synced_standby" and t2.calls == 1
        assert extra.json()["probe_status"] == "standby" and not extra.json()["adapter_mounted"]
        assert extra.json()["health_status"] == "gray" and extra.json()["retry_at"] is None
        aliases = {
            p["account_alias"]: p
            for p in (await client.get(STATUS)).json()["providers"]
            if p["provider"] == "autodl"
        }
        assert aliases[DEFAULT_ALIAS]["adapter_mounted"]
        assert not aliases["second"]["adapter_mounted"]
        assert aliases["second"]["status"] == "synced_standby"
        t2.now += timedelta(seconds=80)
        t2.started.clear()
        t2.release.clear()
        async with asyncio.timeout(2):
            job = asyncio.create_task(runtime.scheduler.refresh(QUERY))
            await t2.started.wait()
            assert (await client.delete(SYNC + "/autodl")).status_code == 200
            assert (await job).status == "unconfigured"
        assert not (await runtime.db.snapshot(source_id(QUERY)))[1]
        assert t2.vault.get_credentials("autodl") is None
        assert t2.vault.get_credentials("autodl", "second") is not None
        assert (await client.delete(SYNC + "/autodl?account_alias=second")).status_code == 200
        assert not await runtime.db.relay_sessions()
        t2.release.set()
        assert (await sync_now(client)).json()["status"] == "active"


@pytest.mark.asyncio
async def test_delayed_alarm_and_opt_out_rate_limit(tmp_path: Path) -> None:
    store = MemorySecretStore()
    t2 = Platform(store)
    sink = Sink(DeliveryGroup.WECHAT)
    muted = True
    app = create_app(
        Settings(data_dir=tmp_path),
        adapters={QUERY: t2},
        clock=t2.clock,
        relay_store=store,
        relay_policies={QUERY: RelayPolicy(60, 0, False)},
        delivery_plan=DeliveryPlan(desktop=None, wechat_primary=sink),
        quiet=lambda _: muted,
    )
    async with session(app) as client:
        runtime: Runtime = app.state.runtime
        assert (await sync_now(client)).json()["status"] == "active"
        t2.now += timedelta(minutes=1)
        t2.failure = AdapterError(status_code=429, retry_after_seconds=90)
        assert (await runtime.scheduler.refresh(QUERY)).status == "unknown"
        retry = await runtime.scheduler.refresh(QUERY)
        assert retry.status == "cooldown" and retry.retry_at == t2.now + timedelta(seconds=90)
        assert not await runtime.db.read("SELECT 1 FROM notifications")
        t2.now += timedelta(seconds=90)
        t2.failure = AdapterError(captcha=True)
        assert (await runtime.scheduler.refresh(QUERY)).status == "circuit_open"
        assert runtime.queue
        await runtime.queue.drain()
        assert not sink.received
        t2.failure = None
        t2.now += timedelta(seconds=60)
        assert (await sync_now(client)).json()["status"] == "active"
        muted = False
        await runtime.queue.drain()
        assert not sink.received
        assert (await runtime.db.read("SELECT status FROM notifications"))[0][0] == "void"


@pytest.mark.asyncio
async def test_vault_error_on_write_and_revoke_fails_closed(tmp_path: Path) -> None:
    store = MemorySecretStore()
    t2 = Platform(store)
    app = create_app(
        Settings(data_dir=tmp_path), adapters={QUERY: t2}, clock=t2.clock, relay_store=store
    )
    async with session(app) as client:
        runtime: Runtime = app.state.runtime
        token = (await client.post(PAIR)).json()["token"]
        with patch.object(store, "set_secret", side_effect=KeyringError(COOKIE["value"])):
            response = await client.post(SYNC, headers={HEADER: token}, json=PAYLOAD)
            assert response.status_code == 503 and COOKIE["value"] not in response.text
            assert not t2.calls and not await runtime.db.relay_sessions()
        assert (await sync_now(client)).json()["status"] == "active"
        with patch.object(store, "delete_secret", side_effect=KeyringError(COOKIE["value"])):
            response = await client.delete(SYNC + "/autodl")
            assert response.status_code == 503 and COOKIE["value"] not in response.text
        pending = (await client.get(STATUS)).json()["providers"][0]
        assert pending["cleanup_pending"] and pending["status"] == "revoke_pending"
        assert not pending["configured"] and pending["health_status"] == "gray"
        assert not await runtime.db.read(
            "SELECT 1 FROM price_intervals WHERE source=? AND ends_at>?",
            source_id(QUERY),
            stamp(t2.now),
        )
        assert not (await runtime.db.snapshot(source_id(QUERY)))[1]
    t2.now += timedelta(hours=1)
    async with session(app) as client:
        assert t2.calls == 1
        runtime = app.state.runtime
        pending = (await client.get(STATUS)).json()["providers"][0]
        assert pending["status"] == "revoke_pending" and pending["cleanup_pending"]
        assert not pending["configured"] and pending["health_status"] == "gray"
        assert not (await runtime.db.snapshot(source_id(QUERY)))[1]
        assert t2.vault.get_credentials("autodl") is not None
        assert (await runtime.scheduler.refresh(QUERY)).status == "unconfigured"
        assert not await runtime.relay.probe_due() and t2.calls == 1
        for _ in range(2):
            assert (await client.delete(SYNC + "/autodl")).json()["revoked"]
        assert t2.vault.get_credentials("autodl") is None
        assert not await runtime.db.relay_sessions()
        assert not (await client.get(STATUS)).json()["providers"][0]["cleanup_pending"]


@pytest.mark.asyncio
async def test_coalesced_sync_honors_retry_after_across_restart(tmp_path: Path) -> None:
    store = MemorySecretStore()
    platform = Platform(store)
    app = create_app(
        Settings(data_dir=tmp_path),
        adapters={QUERY: platform},
        clock=platform.clock,
        relay_store=store,
        relay_policies={QUERY: RelayPolicy(60, 0)},
    )
    async with session(app) as client:
        runtime: Runtime = app.state.runtime
        replies = await asyncio.gather(*(sync_now(client) for _ in range(3)))
        assert sorted(r.json()["probe_status"] for r in replies) == [
            "cooldown",
            "cooldown",
            "published",
        ]
        assert platform.calls == 1
        platform.now += timedelta(seconds=60)
        platform.failure = AdapterError(status_code=429, retry_after_seconds=600)
        platform.release.clear()
        platform.started.clear()
        async with asyncio.timeout(3):
            job = asyncio.create_task(runtime.scheduler.refresh(QUERY, Priority.SCAN))
            await platform.started.wait()
            replacement = asyncio.create_task(sync_now(client))
            await asyncio.sleep(0)
            platform.release.set()
            result = await job
            assert result.status == "circuit_open"
            deadline = platform.now + timedelta(seconds=600)
            assert result.retry_at == deadline
            reply = (await replacement).json()
        assert reply["probe_status"] == "cooldown" and reply["retry_at"] == stamp(deadline)
        assert reply["health_status"] == "red" and reply["last_error_reason"] == "rate_limit"
        token = (await client.post(PAIR)).json()["token"]
        for value in ("new", "latest"):
            saved = await client.post(
                SYNC, headers={HEADER: token}, json=PAYLOAD | {"headers": {"authorization": value}}
            )
            assert saved.json()["probe_status"] == "cooldown"
        assert platform.calls == 2
    platform.failure = None
    platform.now = deadline - timedelta(seconds=1)
    async with session(app) as client:
        runtime = app.state.runtime
        assert platform.calls == 2
        assert (await client.get(STATUS)).json()["providers"][0]["retry_at"] == stamp(deadline)
        assert not await runtime.relay.probe_due()
        assert (await runtime.scheduler.probe(QUERY)).status == "cooldown"
        assert (await client.post(API + "refresh")).json()["results"][0]["status"] == "cooldown"
        assert platform.calls == 2
        platform.now = deadline
        await asyncio.gather(
            runtime.relay.probe_due(), runtime.refresh(Priority.SCAN), runtime.refresh()
        )
        assert platform.calls == 3 and platform.used_headers == [AUTH["Authorization"], "latest"]
        assert not await runtime.relay.probe_due()
        meta = (await client.get(STATUS)).json()["providers"][0]
        assert meta["status"] == "active" and meta["last_error_reason"] is None
        assert meta["health_status"] == "green" and meta["last_error_at"] is None
        platform.now += timedelta(minutes=2)
        assert not await runtime.relay.probe_due() and platform.calls == 3


@pytest.mark.asyncio
async def test_background_poll_recovers_with_latest_credentials(tmp_path: Path) -> None:
    store = MemorySecretStore()
    platform = Platform(store)
    app = create_app(
        Settings(data_dir=tmp_path),
        adapters={QUERY: platform},
        clock=platform.clock,
        relay_store=store,
        relay_policies={QUERY: RelayPolicy(60, 0)},
    )
    async with session(app) as client:
        platform.failure = AdapterError(status_code=401)
        assert (await sync_now(client)).json()["probe_status"] == "circuit_open"
        platform.failure = None
        token = (await client.post(PAIR)).json()["token"]
        deferred = await client.post(
            SYNC, headers={HEADER: token}, json=PAYLOAD | {"headers": {"authorization": "last"}}
        )
        assert deferred.json()["probe_status"] == "cooldown" and platform.calls == 1
        # No manual refresh or sync after moving the clock. Only the runtime's
        # five-second poll can pick up the saved probe before the next scan.
        runtime: Runtime = app.state.runtime
        checked = asyncio.Event()
        original = runtime.check_relay_intents

        async def observe_check() -> None:
            await original()
            checked.set()

        with patch.object(runtime, "check_relay_intents", observe_check):
            platform.now = datetime.fromisoformat(deferred.json()["retry_at"])
            await asyncio.wait_for(checked.wait(), timeout=10)
        assert (await client.get(STATUS)).json()["providers"][0]["status"] == "active"
        assert platform.calls == 2 and platform.used_headers == ["last"]


@pytest.mark.asyncio
async def test_latest_relay_failure_and_health_agree(tmp_path: Path) -> None:
    store = MemorySecretStore()
    platform = Platform(store)
    sink = Sink(DeliveryGroup.WECHAT)
    app = create_app(
        Settings(data_dir=tmp_path),
        adapters={QUERY: platform},
        clock=platform.clock,
        relay_store=store,
        relay_policies={QUERY: RelayPolicy(60, 0)},
        delivery_plan=DeliveryPlan(desktop=None, wechat_primary=sink),
    )
    async with session(app) as client:
        runtime: Runtime = app.state.runtime

        async def check(color: str, reason: str | None) -> None:
            state = (await client.get(API + "health")).json()["providers"][0]
            meta = (await client.get(STATUS)).json()["providers"][0]
            assert meta["health_status"] == state["status"] == color
            assert meta["last_error_reason"] == state["last_error_reason"] == reason
            assert (
                meta["last_error_at"]
                == state["last_error_at"]
                == (stamp(platform.now) if reason else None)
            )
            assert meta["retry_at"] == state["retry_at"]
            if color == "red":
                assert meta["status"] != "active"

        platform.failure = AdapterError(status_code=401)
        assert (await sync_now(client)).json()["probe_status"] == "circuit_open"
        await check("red", "auth")
        for code, reason in ((200, "schema"), (503, "transport"), (403, "auth")):
            platform.now += timedelta(minutes=1)
            platform.failure = AdapterError(status_code=code)
            reply = (await sync_now(client)).json()
            assert reply["status"] == "circuit_open" and reply["last_error_reason"] == reason
            await check("red", reason)
        assert len(await runtime.db.read("SELECT 1 FROM events WHERE kind='relay_circuit'")) == 1
        platform.now += timedelta(minutes=1)
        platform.failure = None
        assert (await sync_now(client)).json()["probe_status"] == "published"
        await check("green", None)
        platform.now += timedelta(minutes=1)
        platform.failure = AdapterError(status_code=200)
        assert (await runtime.scheduler.refresh(QUERY)).status == "unknown"
        await check("red", "schema")
        platform.failure = None
        platform.now += timedelta(minutes=1)
        assert (await runtime.scheduler.refresh(QUERY)).status == "paused"
        assert (await sync_now(client)).json()["status"] == "active"
        await check("green", None)
        platform.failure = AdapterError(status_code=503)
        for color in ("yellow", "yellow", "red"):
            platform.now += timedelta(minutes=1)
            assert (await runtime.scheduler.refresh(QUERY)).status == "unknown"
            await check(color, "transport")
        calls = platform.calls
        platform.failure = None
        platform.now += timedelta(hours=2)
        assert (await client.post(API + "refresh")).json()["results"][0]["status"] == "paused"
        assert platform.calls == calls
    async with session(app) as client:
        assert platform.calls == calls
        assert (await client.post(API + "refresh")).json()["results"][0]["status"] == "paused"
        assert platform.calls == calls
        assert (await sync_now(client)).json()["probe_status"] == "published"
        assert platform.calls == calls + 1

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from gpu_radar.db.writer import Writer
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification, NotificationChannel
from gpu_radar.notifier.queue import Limit, NotificationQueue, Priority
from gpu_radar.notifier.wechat_sandbox import WeChatSandboxChannel, WeChatSandboxConfig

NOW = datetime(2026, 12, 23, tzinfo=UTC)


def message(event: str = "e") -> Notification:
    return Notification(event_id=event, recipient_id="r", title="title", body="body")


async def valid(_message: Notification) -> bool:
    return True


class Channel(NotificationChannel):
    def __init__(
        self, name: str, success: bool = True, barrier: asyncio.Barrier | None = None
    ) -> None:
        self.name = name
        self.calls: list[str] = []
        self.success = success
        self.barrier = barrier
        self.unknown = False

    @property
    def channel(self) -> str:
        return self.name

    @property
    def group(self) -> DeliveryGroup:
        return DeliveryGroup.DESKTOP if self.name == "desktop" else DeliveryGroup.WECHAT

    async def send(self, message: Notification) -> bool:
        self.calls.append(message.event_id)
        if self.unknown:
            raise TimeoutError
        if self.barrier:
            await self.barrier.wait()
        return self.success


@pytest.mark.asyncio
async def test_parallel_groups_and_restart_dedup(tmp_path: Path) -> None:
    barrier = asyncio.Barrier(2)
    desk = Channel("desktop", barrier=barrier)
    phone = Channel("wechat", barrier=barrier)
    plan = DeliveryPlan(desktop=desk, wechat_primary=phone)
    async with Writer(tmp_path / "db") as db:
        q = NotificationQueue(db, plan, valid)
        await asyncio.gather(*(q.enqueue(message()) for _ in range(3)))
    async with Writer(tmp_path / "db") as db:
        q = NotificationQueue(db, plan, valid)
        async with asyncio.timeout(3):
            await asyncio.gather(q.drain(), q.drain())
        await q.enqueue(message())
        await q.drain()
        assert await db.deliveries("e", "r") == {"desktop": "sent", "wechat": "sent"}
        assert desk.calls == phone.calls == ["e"]


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [True, False])
async def test_only_confirmed_failure_enables_fallback(tmp_path: Path, unknown: bool) -> None:
    first = Channel("main", False)
    first.unknown = unknown
    backup = Channel("backup")
    last = Channel("last")
    plan = DeliveryPlan(desktop=None, wechat_primary=first, wechat_fallbacks=(backup, last))
    async with Writer(tmp_path / "db") as db:
        q = NotificationQueue(db, plan, valid)
        await q.enqueue(message())
        await q.drain()
        assert first.calls == ["e"] and not last.calls
        assert backup.calls == ([] if unknown else ["e"])
        state = await db.deliveries("e", "r")
        assert state["main"] == ("unknown" if unknown else "failed")
        assert state["last"] == "skipped"


@pytest.mark.asyncio
@pytest.mark.parametrize("before_first", [True, False])
async def test_void_before_send_or_retry(tmp_path: Path, before_first: bool) -> None:
    phone = Channel("phone", False)
    now = NOW
    checks = 0

    async def review(_message: Notification) -> bool:
        nonlocal checks
        checks += 1
        return now == NOW and not before_first

    async with Writer(tmp_path / "db") as db:
        q = NotificationQueue(
            db, DeliveryPlan(desktop=None, wechat_primary=phone), review, clock=lambda: now
        )
        await q.enqueue(message())
        await q.drain()
        now += timedelta(seconds=31)
        await q.drain()
        assert await db.deliveries("e", "r") == {"phone": "void"}
        assert phone.calls == ([] if before_first else ["e"])
        # On the first attempt revalidate both before claim and immediately before send.
    assert checks == (1 if before_first else 3)


@pytest.mark.asyncio
async def test_priority_quiet_and_reserve(tmp_path: Path) -> None:
    phone = Channel("phone")
    quiet = True
    now = NOW
    async with Writer(tmp_path / "db") as db:
        q = NotificationQueue(
            db,
            DeliveryPlan(desktop=None, wechat_primary=phone),
            valid,
            clock=lambda: now,
            quiet=lambda _: quiet,
            limits={"phone": Limit(3, 1)},
        )
        await q.enqueue(message("digest"), Priority.P2)
        await q.enqueue(message("alert"), Priority.P0)
        await q.drain()
        assert phone.calls == ["alert"]
        quiet = False
        await q.enqueue(message("hit"), Priority.P1)
        await q.drain()
        assert phone.calls == ["alert", "hit"]
        await q.enqueue(message("urgent"), Priority.P0)
        await q.drain()
        assert phone.calls == ["alert", "hit", "urgent"]
        assert (await db.read("SELECT due FROM notifications WHERE event_id='digest'"))[0][
            0
        ].startswith("2026-12-23T16:00:00")
        assert (await db.read("SELECT used FROM channel_limits"))[0][0] == 3
        now += timedelta(days=1)
        await q.drain()
        assert phone.calls[-1] == "digest"


@pytest.mark.asyncio
async def test_restart_does_not_resend_ambiguous_attempt(tmp_path: Path) -> None:
    phone = Channel("phone")
    async with Writer(tmp_path / "db") as db:
        q = NotificationQueue(db, DeliveryPlan(desktop=None, wechat_primary=phone), valid)
        await q.enqueue(message())
        await db.transaction(("UPDATE notifications SET status='sending'", ()))
        await q.start()
        await q.drain()
        await q.close()
        assert not phone.calls
        assert await db.deliveries("e", "r") == {"phone": "unknown"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "payload"),
    [(503, "{}"), (200, "{}"), (200, '{"errcode":"0"}'), (200, ""), (408, "{}")],
)
@pytest.mark.parametrize("fallback", [False, True])
async def test_uncertain_receipts_never_replayed(
    tmp_path: Path, status: int, payload: str, fallback: bool
) -> None:
    posts = 0
    now = NOW

    def respond(req: httpx.Request) -> httpx.Response:
        nonlocal posts
        if req.method == "GET":
            return httpx.Response(200, json={"access_token": "example"})
        posts += 1
        return httpx.Response(status, text=payload)

    config = WeChatSandboxConfig(
        app_id=SecretStr("app"),
        app_secret=SecretStr("test"),
        template_id=SecretStr("template"),
        openid=SecretStr("user"),
    )
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
        Writer(tmp_path / "db") as db,
    ):
        backup = Channel("backup")
        primary = WeChatSandboxChannel(client, config)
        q = NotificationQueue(
            db,
            DeliveryPlan(
                desktop=None, wechat_primary=primary, wechat_fallbacks=(backup,) if fallback else ()
            ),
            valid,
            clock=lambda: now,
        )
        await q.enqueue(message())
        for _ in range(3):
            await q.drain()
            now += timedelta(seconds=31)
        assert posts == 1 and not backup.calls
        expected = {"wechat_sandbox": "unknown"}
        if fallback:
            expected["backup"] = "skipped"
        assert await db.deliveries("e", "r") == expected


@pytest.mark.asyncio
async def test_final_guard_and_corrupt_row(tmp_path: Path) -> None:
    phone = Channel("phone")
    verdicts = iter([True, False, True, True])

    async def check(_msg: Notification) -> bool:
        return next(verdicts)

    async with Writer(tmp_path / "db") as db:
        q = NotificationQueue(
            db, DeliveryPlan(desktop=None, wechat_primary=phone), check, limits={"phone": Limit(1)}
        )
        for uid in ("bad", "expired", "current"):
            await q.enqueue(message(uid))
        await db.transaction(("UPDATE notifications SET message='[]' WHERE event_id='bad'", ()))
        await q.drain()
        assert q.status == "degraded" and phone.calls == ["current"]
        assert await db.deliveries("bad", "r") == {"phone": "error"}
        assert await db.deliveries("expired", "r") == {"phone": "void"}
        assert await db.read("SELECT 1 FROM events WHERE kind='alert'")


@pytest.mark.asyncio
async def test_slow_group_and_urgent_preemption(tmp_path: Path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class Slow(Channel):
        async def send(self, message: Notification) -> bool:
            started.set()
            await release.wait()
            return await super().send(message)

    desktop_done = asyncio.Event()

    class Desk(Channel):
        async def send(self, message: Notification) -> bool:
            await started.wait()
            accepted = await super().send(message)
            if len(self.calls) == 3:
                desktop_done.set()
            return accepted

    async with Writer(tmp_path / "db") as db:
        desk, phone = Desk("desktop"), Slow("wechat")
        q = NotificationQueue(db, DeliveryPlan(desktop=desk, wechat_primary=phone), valid)
        await q.enqueue(message("first"))
        await q.enqueue(message("later"))
        task = asyncio.create_task(q.drain())
        async with asyncio.timeout(3):
            await started.wait()
            await q.enqueue(message("urgent"), Priority.P0)
            await desktop_done.wait()
            assert not phone.calls
            release.set()
            await task
        assert phone.calls == ["first", "urgent", "later"]

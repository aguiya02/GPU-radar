"""Persistent channel attempts. No network or user callbacks inside SQL transactions."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from gpu_radar.core.health import Clock, utcnow
from gpu_radar.db.writer import Statement, Writer, event, stamp
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification, NotificationChannel


@dataclass(frozen=True)
class Review:
    source: str
    version: int
    revision: int
    expires: datetime


class _NotReady(Exception):
    def __init__(self, defer: bool) -> None:
        self.defer = defer
        super().__init__("Notification no longer ready")


type Recheck = Callable[[Notification], Awaitable[bool | Review | None]]
type Quiet = Callable[[datetime], bool]


class Priority(StrEnum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


@dataclass(frozen=True)
class Limit:
    daily: int
    reserve: int = 0

    def __post_init__(self) -> None:
        if not 0 <= self.reserve <= self.daily:
            raise ValueError("Invalid channel quota")


def enqueue_sql(
    plan: DeliveryPlan,
    message: Notification,
    priority: Priority,
    now: datetime,
    *,
    exclude: frozenset[str] = frozenset(),
) -> tuple[Statement, ...]:
    payload = json.dumps(asdict(message), ensure_ascii=False)
    return tuple(
        (
            "INSERT INTO notifications(event_id,recipient_id,channel,group_name,"
            "priority,message,status,due) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(event_id,recipient_id,channel) DO UPDATE SET "
            "message=excluded.message,status=excluded.status,due=excluded.due "
            "WHERE notifications.status='void'",
            (
                message.event_id,
                message.recipient_id,
                channel.channel,
                group.value,
                priority.value,
                payload,
                "pending" if index == 0 else "waiting",
                stamp(now),
            ),
        )
        for group, channels in plan.groups.items()
        if group.value not in exclude
        for index, channel in enumerate(channels)
    )


class NotificationQueue:
    def __init__(
        self,
        db: Writer,
        plan: DeliveryPlan,
        recheck: Recheck,
        *,
        clock: Clock = utcnow,
        quiet: Quiet | None = None,
        limits: Mapping[str, Limit] | None = None,
        max_attempts: int = 3,
        retry_seconds: int = 30,
    ) -> None:
        if max_attempts < 1 or retry_seconds < 1:
            raise ValueError("Invalid retry limits")
        self.db = db
        self.plan = plan
        self.recheck = recheck
        self.clock = clock
        self.quiet = quiet
        self.limits = limits or {}
        self.max_attempts = max_attempts
        self.retry_seconds = retry_seconds
        self._locks = {g: asyncio.Lock() for g in plan.groups}
        self._wake = {g: asyncio.Event() for g in plan.groups}
        self._workers: dict[DeliveryGroup, asyncio.Task[None]] = {}
        self._errors: set[DeliveryGroup] = set()
        self._bad: set[DeliveryGroup] = set()
        self._stopping = False

    async def enqueue(self, message: Notification, priority: Priority = Priority.P1) -> None:
        await self.db.transaction(*enqueue_sql(self.plan, message, priority, self.clock()))
        self.wake()

    @property
    def status(self) -> str:
        if any(t.done() for t in self._workers.values()):
            return "failed"
        if self._errors or self._bad:
            return "degraded"
        return "running" if self._workers else "stopped"

    def group_status(self, group: DeliveryGroup) -> str:
        if group not in self.plan.groups:
            return "disabled"
        worker = self._workers.get(group)
        if worker and worker.done():
            return "failed"
        if group in self._errors or group in self._bad:
            return "degraded"
        return "running" if worker else "stopped"

    def wake(self) -> None:
        for wake in self._wake.values():
            wake.set()

    async def start(self) -> None:
        if self._workers:
            return
        await self.db.transaction(
            ("UPDATE notifications SET status='unknown' WHERE status='sending'", ())
        )
        self._stopping = False
        self._workers = {g: asyncio.create_task(self._run(g)) for g in self.plan.groups}

    async def close(self) -> None:
        self._stopping = True
        self.wake()
        await asyncio.gather(*self._workers.values(), return_exceptions=True)
        self._workers.clear()

    async def _run(self, group: DeliveryGroup) -> None:
        wake = self._wake[group]
        while not self._stopping:
            wake.clear()
            try:
                await self._drain(group)
                self._errors.discard(group)
            except Exception:
                self._errors.add(group)
                if not self._stopping:
                    await asyncio.sleep(1)
                continue
            try:
                await asyncio.wait_for(wake.wait(), 1)
            except TimeoutError:
                continue

    async def drain(self) -> None:
        await asyncio.gather(*(self._drain(g) for g in self.plan.groups))

    async def _drain(self, group: DeliveryGroup) -> None:
        channels = self.plan.groups[group]
        names = json.dumps([c.channel for c in channels])
        # One event per selection also lets a new urgent item pass the backlog.
        async with self._locks[group]:
            for _ in range(32):
                if self._stopping:
                    return
                now = self.clock()
                quiet = self.quiet is not None and self.quiet(now)
                rows = await self.db.read(
                    "SELECT rowid,event_id,recipient_id,channel,message,priority "
                    "FROM notifications WHERE group_name=? AND status='pending' "
                    "AND due<=? AND (?=0 OR priority='P0') "
                    "AND channel IN (SELECT value FROM json_each(?)) "
                    "ORDER BY priority,rowid LIMIT 1",
                    group.value,
                    stamp(now),
                    quiet,
                    names,
                )
                if not rows:
                    return
                row = rows[0]
                try:
                    payload: dict[str, object] = json.loads(row["message"])
                    for field in ("title", "body", "event_id", "recipient_id"):
                        if not isinstance(payload.get(field), str):
                            raise ValueError("Missing delivery text")
                    link: object = payload.get("deep_link")
                    if link is not None and not isinstance(link, str):
                        raise ValueError("Malformed link")
                    if set(payload) - {"title", "body", "event_id", "recipient_id", "deep_link"}:
                        raise ValueError("Unexpected fields")
                    message = Notification(
                        event_id=str(payload["event_id"]),
                        recipient_id=str(payload["recipient_id"]),
                        title=str(payload["title"]),
                        body=str(payload["body"]),
                        deep_link=link,
                    )
                    if (
                        message.event_id != row["event_id"]
                        or message.recipient_id != row["recipient_id"]
                    ):
                        raise ValueError("Malformed delivery")
                    priority = Priority(row["priority"])
                except (ValueError, TypeError, AttributeError, RecursionError):
                    self._bad.add(group)
                    await self.db.transaction(
                        (
                            "UPDATE notifications SET status='error' WHERE rowid=? "
                            "AND status='pending' RETURNING rowid",
                            (row["rowid"],),
                        ),
                        event(
                            "alert",
                            {
                                "product": "notifications",
                                "endpoint": group.value,
                                "reason": "bad_record",
                            },
                            self.clock(),
                        ),
                        guarded=True,
                    )
                    continue
                index = next(i for i, c in enumerate(channels) if c.channel == row["channel"])
                await self._attempt(message, priority, channels, index)
            self._wake[group].set()

    async def _claim(
        self, key: tuple[str, str, str], priority: Priority, review: Review | bool, now: datetime
    ) -> int | None:
        local = now.astimezone(timezone(timedelta(hours=8)))
        day = local.date().isoformat()
        channel = key[2]
        policy = self.limits.get(channel)
        quota = policy.daily if policy else None
        reserve = policy.reserve if policy else 0
        cap = quota if priority == Priority.P0 or quota is None else quota - reserve
        extra: tuple[object, ...] = (True, None, None, None, None, None, None)
        if isinstance(review, Review):
            extra = (
                False,
                review.source,
                key[0],
                review.revision,
                review.version,
                stamp(now),
                stamp(review.expires),
            )
        rows = await self.db.transaction(
            (
                "UPDATE notifications SET status='sending',attempts=attempts+1 WHERE "
                "event_id=? AND recipient_id=? AND channel=? AND status='pending' AND due<=? AND "
                "(? IS NULL OR COALESCE((SELECT used FROM channel_limits "
                "WHERE channel=? AND day=?),0)<?) AND (? OR EXISTS("
                "SELECT 1 FROM matches m JOIN intent_revisions r USING(intent_id) "
                "JOIN snapshots s ON s.source=? WHERE m.event_id=? AND r.revision=? "
                "AND s.valid=1 AND s.version=? AND ?<?)) RETURNING attempts",
                (*key, stamp(now), cap, channel, day, cap, *extra),
            ),
            (
                "INSERT INTO channel_limits VALUES(?,?,1,?,?) "
                "ON CONFLICT(channel,day) DO UPDATE SET "
                "used=used+1,quota=excluded.quota,reserved=excluded.reserved",
                (channel, day, quota, reserve),
            ),
            guarded=True,
        )
        if rows[0]:
            return rows[0][0][0]
        midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        await self.db.transaction(
            (
                "UPDATE notifications SET due=CASE WHEN ? IS NOT NULL AND "
                "COALESCE((SELECT used FROM channel_limits WHERE channel=? AND day=?),0)>=? "
                "THEN ? ELSE ? END WHERE event_id=? AND recipient_id=? "
                "AND channel=? AND status='pending'",
                (cap, channel, day, cap, stamp(midnight), stamp(now + timedelta(seconds=2)), *key),
            )
        )
        return None

    async def _review(self, message: Notification) -> Review | bool:
        try:
            async with asyncio.timeout(10):
                valid = await self.recheck(message)
        except Exception:
            valid = None
        if valid is None or valid is False:
            raise _NotReady(valid is None)
        return valid

    async def _attempt(
        self,
        message: Notification,
        priority: Priority,
        channels: tuple[NotificationChannel, ...],
        index: int,
    ) -> None:
        channel = channels[index]
        identity = (message.event_id, message.recipient_id)
        group = channel.group.value
        key = (*identity, channel.channel)

        async def check() -> None:
            await self._review(message)

        attempts: int = 0
        claimed = False
        claim_time = self.clock()
        try:
            review = await self._review(message)
            claim_time = self.clock()
            count = await self._claim(key, priority, review, claim_time)
            if count is None:
                return
            attempts = count
            claimed = True
            async with asyncio.timeout(15):
                accepted = await channel.send_checked(message, check)
        except _NotReady as reason:
            changes: list[Statement] = []
            if reason.defer:
                changes.append(
                    (
                        "UPDATE notifications SET status='pending',due=?,attempts=attempts-? "
                        "WHERE event_id=? AND recipient_id=? AND channel=? AND status=?",
                        (
                            stamp(self.clock() + timedelta(seconds=2)),
                            int(claimed),
                            *key,
                            "sending" if claimed else "pending",
                        ),
                    )
                )
            else:
                changes.append(
                    (
                        "UPDATE notifications SET status='void' WHERE event_id=? "
                        "AND recipient_id=? "
                        "AND group_name=? AND status IN ('pending','waiting','sending')",
                        (*identity, group),
                    )
                )
            if claimed:
                day = claim_time.astimezone(timezone(timedelta(hours=8))).date().isoformat()
                changes.append(
                    (
                        "UPDATE channel_limits SET used=used-1 "
                        "WHERE channel=? AND day=? AND used>0",
                        (channel.channel, day),
                    )
                )
            await self.db.transaction(*changes)
            return
        except Exception:
            if not claimed:
                raise
            accepted = None
        following = index + 1 < len(channels)
        due = self.clock()
        if accepted is True:
            status = "sent"
        elif accepted is not False:
            status = "unknown"
        elif not following and attempts < self.max_attempts:
            status = "pending"
            due += timedelta(seconds=self.retry_seconds)
        else:
            status = "failed"
        actions: list[Statement] = [
            (
                "UPDATE notifications SET status=?,due=?,accepted_at=? WHERE event_id=? "
                "AND recipient_id=? AND channel=? AND status='sending' RETURNING channel",
                (status, stamp(due), stamp(due) if status == "sent" else None, *key),
            )
        ]
        if status == "failed" and following:
            actions.append(
                (
                    "UPDATE notifications SET status='pending' WHERE event_id=? AND "
                    "recipient_id=? AND channel=? AND status='waiting'",
                    (*identity, channels[index + 1].channel),
                )
            )
        elif status in ("sent", "unknown"):
            actions.append(
                (
                    "UPDATE notifications SET status='skipped' WHERE event_id=? AND "
                    "recipient_id=? AND group_name=? AND status='waiting'",
                    (*identity, group),
                )
            )
        await self.db.transaction(*actions, guarded=True)

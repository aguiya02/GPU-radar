"""Priority queue and cancellation-safe single-flight reads. No snapshot is used as a fetch."""

import asyncio
import hashlib
import json
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import astuple, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from itertools import count
from time import monotonic_ns

from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery, ReadOnlyAdapter
from gpu_radar.core.health import (
    MAX_SERVER_DELAY,
    TRANSIENT_FAILURES,
    Clock,
    Failure,
    HealthKey,
    HealthMonitor,
    utcnow,
)
from gpu_radar.core.history import representative_offers
from gpu_radar.core.models import GPUOffer
from gpu_radar.db.writer import Statement, Writer, event, invalidate_history

MAX_OFFERS_PER_SOURCE = 2048
MAX_RECOVERY_SECONDS = 300
_SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def validate_identifier_alias(
    value: str, *, field_name: str, forbidden_secrets: frozenset[str] = frozenset()
) -> str:
    """Ensure scopes/recipients are non-secret local aliases, never raw credentials."""
    if not value or not _SAFE_ALIAS_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be a safe local alias")
    if value in forbidden_secrets:
        raise ValueError(f"{field_name} must not contain a secret credential")
    return value


def _retry_deadline(now: datetime, seconds: int) -> datetime:
    maximum = datetime.max.replace(tzinfo=UTC)
    if seconds >= (maximum - now).total_seconds():
        return maximum
    return now + timedelta(seconds=seconds)


class Priority(IntEnum):
    PROTECTION = 0
    RECHECK = 1
    WISHLIST = 2
    MANUAL = 3
    SCAN = 4


def canonical(q: OfferQuery) -> OfferQuery:
    return replace(q, canonical_params=tuple(sorted(q.canonical_params)))


def source_id(q: OfferQuery) -> str:
    return hashlib.sha256(json.dumps(astuple(canonical(q))).encode()).hexdigest()


def scope_of(q: OfferQuery) -> HealthKey:
    return HealthKey(q.product, q.credential_scope, q.region, q.endpoint)


@dataclass(frozen=True)
class RelayPolicy:
    min_interval_seconds: int = 45
    jitter_seconds: int = 15
    circuit_break_on_rate_limit: bool = True

    def __post_init__(self) -> None:
        if (
            type(self.min_interval_seconds) is not int
            or self.min_interval_seconds < 45
            or type(self.jitter_seconds) is not int
            or self.jitter_seconds < 0
            or type(self.circuit_break_on_rate_limit) is not bool
        ):
            raise ValueError("Invalid relay policy")

    def next_allowed(self, now: datetime) -> datetime:
        seconds = self.min_interval_seconds + secrets.randbelow(self.jitter_seconds + 1)
        return now + timedelta(seconds=seconds)


@dataclass(frozen=True)
class Refresh:
    source: str
    status: str
    version: int | None = None
    retry_at: datetime | None = None
    complete: bool = True


@dataclass
class _Flight:
    priority: Priority
    future: asyncio.Future[Refresh]
    order: int
    running: bool = False
    early_recovery: bool = False
    relay_read: asyncio.Task[OfferPage] | None = None


class Scheduler:
    def __init__(
        self,
        db: Writer,
        adapters: Mapping[OfferQuery, ReadOnlyAdapter],
        *,
        clock: Clock = utcnow,
        workers: int = 4,
        timeout: int = 20,
        max_offers_per_source: int = MAX_OFFERS_PER_SOURCE,
        forbidden_secrets: frozenset[str] = frozenset(),
        relay_policies: Mapping[OfferQuery, RelayPolicy] | None = None,
        relay_unconfigured: set[OfferQuery] | None = None,
    ) -> None:
        if workers < 1 or timeout <= 0:
            raise ValueError("Invalid scheduler limits")
        if (
            type(max_offers_per_source) is not int
            or not 1 <= max_offers_per_source <= MAX_OFFERS_PER_SOURCE
        ):
            raise ValueError("Invalid per-source offer limit")
        self.max_offers_per_source = max_offers_per_source
        self.db = db
        self.clock = clock
        self.health = HealthMonitor(db, clock)
        self.adapters = {canonical(q): a for q, a in adapters.items()}
        self.relay_policies = {canonical(q): p for q, p in (relay_policies or {}).items()}
        self.relay_unconfigured = {canonical(q) for q in relay_unconfigured or ()}
        self.relay_open: set[OfferQuery] = set()
        self._relay_next: dict[tuple[str, str], datetime] = {}
        if (
            not self.relay_policies.keys() <= self.adapters.keys()
            or not self.relay_unconfigured <= self.relay_policies.keys()
            or any(q.credential_scope == "public" for q in self.relay_policies)
        ):
            raise ValueError("Relay policies require registered private queries")
        self.relay_alert: Callable[[HealthKey, Failure, datetime], tuple[Statement, ...]] | None = (
            None
        )
        self.wake_notifications: Callable[[], None] | None = None
        for q in self.adapters:
            validate_identifier_alias(
                q.credential_scope,
                field_name="credential_scope",
                forbidden_secrets=forbidden_secrets,
            )
        self.timeout = timeout
        self._limit = workers
        self._serial = count()
        self._versions = count(1)
        self._flights: dict[OfferQuery, _Flight] = {}
        self._ready = asyncio.Event()
        self._workers: list[asyncio.Task[None]] = []
        self._busy: set[HealthKey | tuple[str, str]] = set()
        self._probes: set[OfferQuery] = set()
        self._closing = False

    async def start(self) -> None:
        if self._workers:
            return
        rows = await self.db.read("SELECT COALESCE(MAX(version),0) FROM snapshots")
        self._versions = count(rows[0][0] + 1)
        self._closing = False
        self._workers = [asyncio.create_task(self._worker()) for _ in range(self._limit)]

    async def close(self) -> None:
        self._closing = True
        tasks, self._workers = self._workers, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for flight in self._flights.values():
            flight.future.cancel()
        self._flights.clear()

    def resume(self, query: OfferQuery) -> None:
        """Allow one probe after an operator fixes a red endpoint. Do not reset its health."""
        q = canonical(query)
        if q not in self.relay_policies:
            self._probes.add(q)

    async def relay_deadline(self, queries: set[OfferQuery]) -> datetime | None:
        """Include persisted deadlines after a restart and across sibling endpoints."""
        deadline = None
        for q in queries:
            account = q.product, q.credential_scope
            saved = await self.db.health(scope_of(q).key)
            current = self._relay_next.get(account)
            if saved and saved[2] and (not current or saved[2] > current):
                current = self._relay_next[account] = saved[2]
            if current and (not deadline or current > deadline):
                deadline = current
        return deadline

    async def prepare_relay_sync(self, queries: set[OfferQuery]) -> None:
        # A simultaneous market read owns its cooldown (including Retry-After).
        # Drain it before replacing credentials. Only revoke may cancel that read.
        while flights := [self._flights[q].future for q in queries if q in self._flights]:
            await asyncio.gather(*(asyncio.shield(f) for f in flights))
        self.relay_unconfigured.update(queries)

    async def suspend_relay(self, queries: set[OfferQuery]) -> None:
        """Close admission and cancel old reads before revoking a session."""
        self.relay_unconfigured.update(queries)
        self._probes.difference_update(queries)
        for q in queries:
            if flight := self._flights.get(q):
                if not flight.running:
                    self._flights.pop(q)
                    flight.future.set_result(Refresh(source_id(q), "unconfigured"))
                    continue
                if flight.relay_read:
                    flight.relay_read.cancel()
                await asyncio.shield(flight.future)

    async def probe(self, query: OfferQuery) -> Refresh:
        q = canonical(query)
        existing = self._flights.get(q)
        if existing:
            await asyncio.shield(existing.future)
        if q in self.relay_unconfigured:
            return Refresh(source_id(q), "unconfigured")
        self._probes.add(q)
        return await self.refresh(q, Priority.RECHECK)

    async def refresh(
        self, query: OfferQuery, priority: Priority = Priority.SCAN, *, startup: bool = False
    ) -> Refresh:
        if not self._workers:
            raise RuntimeError("Scheduler not running")
        q = canonical(query)
        if q not in self.adapters:
            raise ValueError("Unregistered offer query")
        if q in self.relay_unconfigured:
            return Refresh(source_id(q), "unconfigured")
        flight = self._flights.get(q)
        if flight is None:
            flight = _Flight(
                priority, asyncio.get_running_loop().create_future(), next(self._serial)
            )
            self._flights[q] = flight
        elif not flight.running and priority < flight.priority:
            flight.priority = priority
            flight.order = next(self._serial)
        # A manual request can join a higher-priority wishlist flight. Preserve
        # its recovery intent independently of queue order, for this flight only.
        flight.early_recovery |= startup or priority == Priority.MANUAL
        self._ready.set()
        return await asyncio.shield(flight.future)

    @staticmethod
    def _key(q: OfferQuery) -> HealthKey | tuple[str, str]:
        return scope_of(q) if q.credential_scope == "public" else (q.product, q.credential_scope)

    async def _worker(self) -> None:
        while not self._closing:
            await self._ready.wait()
            # Select and reserve without yielding. Blocked scopes retain their priority.
            selected = min(
                (
                    (q, f)
                    for q, f in self._flights.items()
                    if not f.running and self._key(q) not in self._busy
                ),
                default=None,
                key=lambda item: (item[1].priority, item[1].order),
            )
            if selected is None:
                self._ready.clear()
                continue
            q, flight = selected
            key = self._key(q)
            self._busy.add(key)
            flight.running = True
            try:
                # Cancellation of an individual adapter must not retire this worker.
                result = await asyncio.create_task(self._fetch(q))
            except asyncio.CancelledError:
                if self._closing:
                    flight.future.cancel()
                    raise
                flight.future.set_exception(RuntimeError("Adapter cancelled"))
            except Exception:
                flight.future.set_exception(RuntimeError("Snapshot storage failed"))
            else:
                flight.future.set_result(result)
            finally:
                self._busy.discard(key)
                self._flights.pop(q, None)
                self._ready.set()

    async def _fetch(self, q: OfferQuery) -> Refresh:
        scope = scope_of(q)
        source = source_id(q)
        rows = await self.db.read(
            "SELECT observed_at FROM source_observations WHERE source=?", source
        )
        last = datetime.fromisoformat(rows[0][0]) if rows else None
        saved = await self.db.health(scope.key)
        probe = q in self._probes
        self._probes.discard(q)
        policy = self.relay_policies.get(q)
        if q in self.relay_unconfigured:
            return Refresh(source, "unconfigured")
        account = q.product, q.credential_scope
        if policy:
            pending = await self.db.read(
                "SELECT probe_pending FROM relay_sessions WHERE provider=? AND account_alias=?",
                *account,
            )
            probe = probe or bool(pending and pending[0][0])
        if q in self.relay_open and not probe:
            return Refresh(source, "paused", retry_at=self._relay_next.get(account))
        # Protect even a read whose timestamp/commit is rejected. Normal successful
        # and failed reads additionally persist their deadline across restarts.
        deadline = self._relay_next.get(account)
        if last and self.clock() < last:
            return await self._clock_anomaly(scope, source, last)
        retry = deadline
        if saved:
            state, _, persisted = saved
            if persisted and (not retry or persisted > retry):
                retry = persisted
            if state.status == "red" and not probe:
                if policy or not await self.health.can_retry_red(
                    scope, state, retry, early=self._flights[q].early_recovery
                ):
                    return Refresh(source, "paused", retry_at=retry)
                # Only the locally generated part of a soft-red backoff can be skipped.
                retry = None
        if retry and retry > self.clock():
            return Refresh(source, "cooldown" if policy else "backoff", retry_at=retry)
        version = next(self._versions)
        started = monotonic_ns()
        items: list[GPUOffer] = []
        snapshot_complete = True
        seen: set[str | None] = set()
        page = q.page
        failure: Failure | None = None
        delay: int | None = None
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    if q in self.relay_unconfigured:
                        return Refresh(source, "unconfigured")
                    if page in seen or len(seen) >= 1000:
                        failure = "partial"
                        break
                    seen.add(page)
                    read = self.adapters[q].fetch_offers(replace(q, page=page))
                    if policy:
                        # Revoke can interrupt a slow network read, never a database commit.
                        flight = self._flights[q]
                        flight.relay_read = asyncio.create_task(read)
                        try:
                            response = await flight.relay_read
                        except asyncio.CancelledError:
                            if q in self.relay_unconfigured and not self._closing:
                                return Refresh(source, "unconfigured")
                            raise
                        finally:
                            flight.relay_read = None
                    else:
                        response = await read
                    # Count all pages before validation or deduplication. A partial
                    # snapshot would incorrectly invalidate omitted configurations.
                    if len(items) + len(response.offers) > self.max_offers_per_source:
                        failure = "schema"
                        break
                    validated_page: list[GPUOffer] = []
                    for raw_item in response.offers:
                        item = GPUOffer.model_validate(raw_item.model_dump(mode="python"))
                        if item.account_id is not None and item.account_id != q.credential_scope:
                            raise ValueError("Account mismatch")
                        if q.credential_scope == "public" and (
                            item.price_level == "P3"
                            or item.access_mode in ("AUTH_READONLY", "AUTH_GENERAL")
                        ):
                            raise ValueError("Private offer in a public scope")
                        validated_page.append(item)
                    snapshot_complete = snapshot_complete and getattr(response, "complete", True)
                    items.extend(validated_page)
                    page = response.next_page
                    if page is None:
                        break
        except AdapterError as exc:
            delay = exc.retry_after_seconds
            if exc.captcha:
                failure = "captcha"
            elif exc.status_code in (401, 403):
                failure = "auth"
            elif exc.status_code == 429:
                failure = "rate_limit"
            elif exc.status_code is not None and 200 <= exc.status_code < 300:
                failure = "schema"
            else:
                failure = "partial" if len(seen) > 1 else "transport"
        except (ValueError, KeyError, TypeError, AttributeError):
            failure = "schema"
        except Exception:
            failure = "partial" if len(seen) > 1 else "transport"
        latency = (monotonic_ns() - started) // 1_000_000
        observed = self.clock()
        if q in self.relay_unconfigured:
            return Refresh(source, "unconfigured")
        cooldown = policy.next_allowed(observed) if policy else None
        if cooldown:
            if delay is not None and delay >= 0:
                cooldown = max(cooldown, _retry_deadline(observed, delay))
            self._relay_next[account] = cooldown
        if (
            policy
            and cooldown
            and (
                failure in ("auth", "captcha")
                or (failure == "rate_limit" and policy.circuit_break_on_rate_limit)
            )
        ):
            return await self._open_circuit(scope, source, failure, latency, observed, cooldown)
        if last and observed < last:
            return await self._clock_anomaly(scope, source, last)
        if not failure:
            try:
                items = list(representative_offers(items).values())
                if any(
                    o.fetched_at > observed or (last is not None and o.fetched_at < last)
                    for o in items
                ):
                    return await self._clock_anomaly(scope, source, last)
                published = await self._publish(
                    scope,
                    source,
                    items,
                    version,
                    latency,
                    observed,
                    cooldown,
                    complete=snapshot_complete,
                )
                if policy and published.status == "published":
                    self.relay_open.discard(q)
                return published
            except ValueError:
                failure = "schema"
        failures = saved[0].consecutive_failures if saved else 0
        return await self._failed(scope, source, failure, delay, failures, latency, cooldown)

    async def _open_circuit(
        self,
        scope: HealthKey,
        source: str,
        reason: Failure,
        latency: int,
        now: datetime,
        retry_at: datetime,
    ) -> Refresh:
        # Workers serialize private scopes by (product, account). Persist the alarm and
        # red state together, including the notification jobs for the first transition.
        changes = await self.health.record(
            scope, latency=latency, failure=reason, pause=True, invalidate_auth=True, retry=retry_at
        )
        changes += (("UPDATE snapshots SET valid=0 WHERE health_key=?", (scope.key,)),)
        changes += invalidate_history(scope.key, now)
        affected = {
            q
            for q in self.relay_policies
            if (q.product, q.credential_scope) == (scope.product, scope.account_id)
        }
        self.relay_open.update(affected)
        siblings = {scope_of(q) for q in affected}
        for sibling in siblings - {scope}:
            changes += await self.health.invalidate_account(sibling)
            changes += invalidate_history(sibling.key, now)
        opened = await self.db.read(
            "SELECT 1 FROM relay_sessions WHERE provider=? AND account_alias=? "
            "AND status='circuit_open'",
            scope.product,
            scope.account_id,
        )
        if not opened and self.relay_alert:
            changes += self.relay_alert(scope, reason, now)
        await self.db.mark_relay_circuit_open(
            scope.product, scope.account_id, reason, now, extra=changes
        )
        if not opened and self.wake_notifications:
            self.wake_notifications()
        return Refresh(source, "circuit_open", retry_at=retry_at)

    async def _clock_anomaly(self, scope: HealthKey, source: str, last: datetime | None) -> Refresh:
        # Do not call _failed: an out-of-order failure must not truncate evidence.
        await self.db.transaction(
            ("UPDATE snapshots SET valid=0 WHERE source=?", (source,)),
            (
                "UPDATE provider_health SET payload=json_set(payload,'$.status','yellow') "
                "WHERE health_key=? AND json_extract(payload,'$.status')='green'",
                (scope.key,),
            ),
            event(
                "alert",
                {"product": scope.product, "endpoint": scope.endpoint, "reason": "clock_anomaly"},
                self.clock(),
            ),
        )
        return Refresh(source, "clock_anomaly", retry_at=last)

    async def _failed(
        self,
        scope: HealthKey,
        source: str,
        failure: Failure,
        delay: int | None,
        failures: int,
        latency: int,
        cooldown: datetime | None,
    ) -> Refresh:
        now = self.clock().astimezone(UTC)
        server_retry_at = _retry_deadline(now, delay) if delay is not None and delay >= 0 else None
        if delay is None or delay < 0:
            delay = (1 << min(failures + 1, 8)) + secrets.randbelow(3)
        if cooldown is None and failure in TRANSIENT_FAILURES and failures >= 2:
            # Space red probes 60, 120, 240, then 300 seconds apart. Never
            # shorten an explicit server delay, including on a partial page.
            local = min(MAX_RECOVERY_SECONDS, (60 << min(failures - 2, 3)) + secrets.randbelow(6))
            delay = max(delay, local)
        retry_at = _retry_deadline(now, delay)
        pause = delay > MAX_SERVER_DELAY.total_seconds() or retry_at == datetime.max.replace(
            tzinfo=UTC
        )
        if cooldown:
            retry_at = max(retry_at, cooldown)
            self._relay_next[scope.product, scope.account_id] = retry_at
        changes = await self.health.record(
            scope,
            latency=latency,
            failure=failure,
            retry=retry_at,
            server_retry_at=server_retry_at,
            pause=pause,
            relay=cooldown is not None,
        )
        if failure in ("auth", "captcha") and scope.account_id != "public":
            for sibling in {scope_of(query) for query in self.adapters}:
                if (
                    sibling != scope
                    and sibling.product == scope.product
                    and sibling.account_id == scope.account_id
                ):
                    self._probes.difference_update(
                        [q for q in self._probes if scope_of(q) == sibling]
                    )
                    changes += await self.health.invalidate_account(sibling)
                    changes += invalidate_history(sibling.key, now)
        await self.db.transaction(
            ("UPDATE snapshots SET valid=0 WHERE health_key=?", (scope.key,)),
            *invalidate_history(scope.key, now),
            *changes,
        )
        return Refresh(source, "unknown", retry_at=retry_at)

    async def _publish(
        self,
        scope: HealthKey,
        source: str,
        items: list[GPUOffer],
        version: int,
        latency: int,
        observed: datetime,
        cooldown: datetime | None,
        *,
        complete: bool,
    ) -> Refresh:
        expiry = min(
            (
                t
                for o in items
                for t in (o.stock_expires_at, o.price_expires_at, o.expires_at)
                if t is not None
            ),
            default=self.clock() + timedelta(minutes=5),
        )
        changes = await self.health.record(scope, latency=latency, expiry=expiry, retry=cooldown)
        if cooldown:
            changes += (
                (
                    "UPDATE relay_sessions SET status='active',probe_pending=0,"
                    "last_error_reason=NULL,last_error_at=NULL "
                    "WHERE provider=? AND account_alias=?",
                    (scope.product, scope.account_id),
                ),
            )
        notification = event(
            "snapshot",
            {"source": source, "version": version, "count": len(items), "complete": complete},
            self.clock(),
        )
        published = await self.db.save_snapshot(
            source,
            version,
            tuple(items),
            health_key=scope.key,
            extra=(*changes, notification),
            observed_at=observed,
            complete=complete,
        )
        return Refresh(source, "published" if published else "stale", version, complete=complete)

"""Priority queue and cancellation-safe single-flight reads. No snapshot is used as a fetch."""

import asyncio
import hashlib
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import astuple, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from itertools import count
from time import monotonic_ns

from gpu_radar.adapters.base import AdapterError, OfferQuery, ReadOnlyAdapter
from gpu_radar.core.health import Clock, Failure, HealthKey, HealthMonitor, utcnow
from gpu_radar.core.history import representative_offers
from gpu_radar.core.models import GPUOffer
from gpu_radar.db.writer import Writer, event, invalidate_history

MAX_OFFERS_PER_SOURCE = 2048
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
class Refresh:
    source: str
    status: str
    version: int | None = None
    retry_at: datetime | None = None


@dataclass
class _Flight:
    priority: Priority
    future: asyncio.Future[Refresh]
    order: int
    running: bool = False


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
        self._probes.add(canonical(query))

    async def probe(self, query: OfferQuery) -> Refresh:
        q = canonical(query)
        existing = self._flights.get(q)
        if existing:
            await asyncio.shield(existing.future)
        self.resume(q)
        return await self.refresh(q, Priority.RECHECK)

    async def refresh(self, query: OfferQuery, priority: Priority = Priority.MANUAL) -> Refresh:
        if not self._workers:
            raise RuntimeError("Scheduler not running")
        q = canonical(query)
        if q not in self.adapters:
            raise ValueError("Unregistered offer query")
        flight = self._flights.get(q)
        if flight is None:
            flight = _Flight(
                priority, asyncio.get_running_loop().create_future(), next(self._serial)
            )
            self._flights[q] = flight
        elif not flight.running and priority < flight.priority:
            flight.priority = priority
            flight.order = next(self._serial)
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
        if last and self.clock() < last:
            return await self._clock_anomaly(scope, source, last)
        if saved:
            state, _, retry = saved
            if state.status == "red" and not probe:
                return Refresh(source, "paused", retry_at=retry)
            if retry and retry > self.clock():
                return Refresh(source, "backoff", retry_at=retry)
        version = next(self._versions)
        started = monotonic_ns()
        items: list[GPUOffer] = []
        seen: set[str | None] = set()
        page = q.page
        failure: Failure | None = None
        delay: int | None = None
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    if page in seen or len(seen) >= 1000:
                        failure = "partial"
                        break
                    seen.add(page)
                    response = await self.adapters[q].fetch_offers(replace(q, page=page))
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
                    items.extend(validated_page)
                    page = response.next_page
                    if page is None:
                        break
        except AdapterError as exc:
            delay = exc.retry_after_seconds
            if exc.status_code in (401, 403):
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
                return await self._publish(scope, source, items, version, latency, observed)
            except ValueError:
                failure = "schema"
        failures = saved[0].consecutive_failures if saved else 0
        return await self._failed(scope, source, failure, delay, failures, latency)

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
    ) -> Refresh:
        if delay is None or delay < 0:
            delay = (1 << min(failures + 1, 8)) + secrets.randbelow(3)
        now = self.clock().astimezone(UTC)
        maximum = datetime.max.replace(tzinfo=UTC)
        pause = delay > 86400 * 30 or delay >= (maximum - now).total_seconds()
        retry_at = (
            maximum if delay >= (maximum - now).total_seconds() else now + timedelta(seconds=delay)
        )
        changes = await self.health.record(
            scope, latency=latency, failure=failure, retry=retry_at, pause=pause
        )
        if failure == "auth" and scope.account_id != "public":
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
        changes = await self.health.record(scope, latency=latency, expiry=expiry)
        notification = event(
            "snapshot", {"source": source, "version": version, "count": len(items)}, self.clock()
        )
        published = await self.db.save_snapshot(
            source,
            version,
            tuple(items),
            health_key=scope.key,
            extra=(*changes, notification),
            observed_at=observed,
        )
        return Refresh(source, "published" if published else "stale", version)

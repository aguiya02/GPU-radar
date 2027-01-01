import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery
from gpu_radar.core.scheduler import Priority, Scheduler, scope_of, source_id
from gpu_radar.db.writer import Writer
from gpu_radar.main import MOCK_QUERY, MockAdapter


class Probe(MockAdapter):
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 23, tzinfo=UTC)
        super().__init__(lambda: self.now)
        self.calls: list[OfferQuery] = []
        self.error: Exception | None = None
        self.partial = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        self.calls.append(query)
        self.entered.set()
        await self.release.wait()
        if self.error:
            raise self.error
        if self.partial:
            if query.page:
                raise TimeoutError
            return OfferPage(offers=(), next_page="next")
        return await super().fetch_offers(query)


@pytest.mark.asyncio
async def test_single_flight_cancellation_and_accounts(tmp_path: Path) -> None:
    probe = Probe()
    probe.release.clear()
    private = replace(MOCK_QUERY, credential_scope="different")
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, {MOCK_QUERY: probe, private: probe}, clock=probe.clock)
        await s.start()
        try:
            jobs = [asyncio.create_task(s.refresh(MOCK_QUERY, Priority.WISHLIST)) for _ in range(5)]
            await asyncio.wait_for(probe.entered.wait(), 2)
            other = asyncio.create_task(s.refresh(private))
            extra = asyncio.create_task(s.refresh(MOCK_QUERY))
            await asyncio.sleep(0)
            extra.cancel()
            with pytest.raises(asyncio.CancelledError):
                await extra
            probe.release.set()
            answers = await asyncio.gather(*jobs)
            assert (await other).source != answers[0].source
            assert len(set(answers)) == 1
            assert probe.calls.count(MOCK_QUERY) == 1
            assert probe.calls.count(private) == 1
        finally:
            await s.close()


@pytest.mark.asyncio
async def test_priority_and_queued_promotion(tmp_path: Path) -> None:
    probe = Probe()
    probe.release.clear()
    a, b, c, d = [replace(MOCK_QUERY, region=str(i)) for i in range(4)]
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, dict.fromkeys((a, b, c, d), probe), clock=probe.clock, workers=1)
        await s.start()
        try:
            first = asyncio.create_task(s.refresh(a))
            await asyncio.wait_for(probe.entered.wait(), 2)
            rest = [
                asyncio.create_task(s.refresh(q, p))
                for q, p in (
                    (b, Priority.SCAN),
                    (c, Priority.SCAN),
                    (d, Priority.MANUAL),
                    (c, Priority.PROTECTION),
                )
            ]
            await asyncio.sleep(0)
            probe.release.set()
            await asyncio.gather(first, *rest)
            assert probe.calls == [a, c, d, b]
        finally:
            await s.close()


@pytest.mark.asyncio
async def test_retry_health_and_recovery(tmp_path: Path) -> None:
    probe = Probe()
    q = MOCK_QUERY
    scope = scope_of(q)
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, {q: probe}, clock=probe.clock)
        await s.start()
        try:
            assert (await s.health.get(scope)).status == "gray"
            assert (await s.refresh(q)).status == "published"
            assert (await s.health.get(scope)).status == "green"
            probe.error = AdapterError(status_code=429, retry_after_seconds=45)
            result = await s.refresh(q)
            assert result.retry_at == probe.now + timedelta(seconds=45)
            probe.now += timedelta(seconds=44)
            assert (await s.refresh(q)).status == "backoff"
            assert len(probe.calls) == 2
            yellow = await s.health.get(scope)
            assert yellow.status == "yellow" and yellow.rate_limit_count == 1
            assert yellow.success_rate_24h == Decimal("0.5") and yellow.latency_p95 is not None
            probe.now += timedelta(seconds=1)
            probe.error = TimeoutError()
            second = await s.refresh(q)
            assert second.retry_at and second.retry_at >= probe.now + timedelta(seconds=4)
            probe.now = second.retry_at
            third = await s.refresh(q)
            assert (await s.health.get(scope)).status == "red"
            assert third.retry_at and 60 <= (third.retry_at - probe.now).total_seconds() <= 65
            for expected in (120, 240, 300, 300):
                before = len(probe.calls)
                probe.now = third.retry_at - timedelta(microseconds=1)
                for priority in (Priority.SCAN, Priority.WISHLIST):
                    assert (await s.refresh(q, priority)).status == "paused"
                assert len(probe.calls) == before
                probe.now = third.retry_at
                third = await s.refresh(q, Priority.SCAN)
                assert third.status == "unknown" and third.retry_at
                assert (
                    expected
                    <= (third.retry_at - probe.now).total_seconds()
                    <= min(300, expected + 5)
                )
                assert len(probe.calls) == before + 1
                assert (await s.health.get(scope)).status == "red"
                assert len(await db.read("SELECT 1 FROM events WHERE kind='alert'")) == 1
            probe.error = None
            probe.now = third.retry_at
            answers = await asyncio.gather(*(s.refresh(q, Priority.SCAN) for _ in range(4)))
            assert len(set(answers)) == 1 and answers[0].status == "published"
            assert len(probe.calls) == before + 2
            recovered = await s.health.get(scope)
            assert recovered.status == "green" and recovered.consecutive_failures == 0
            assert (await db.snapshot(source_id(q)))[1]
            probe.now += timedelta(days=2)
            expired = await s.health.get(scope)
            assert expired.status == "yellow" and expired.data_age_seconds == 172800
            assert expired.success_rate_24h is None
        finally:
            await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        AdapterError(status_code=401),
        AdapterError(status_code=403),
        AdapterError(captcha=True),
        AdapterError(status_code=200),
        ValueError("private"),
    ],
)
async def test_red_alert(tmp_path: Path, failure: Exception) -> None:
    probe = Probe()
    probe.error = failure
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, {MOCK_QUERY: probe}, clock=probe.clock)
        await s.start()
        try:
            assert (await s.refresh(MOCK_QUERY)).status == "unknown"
            state = await s.health.get(scope_of(MOCK_QUERY))
            assert state.status == "red"
            assert state.auth_status == "invalid" or state.schema_error_count == 1
            rows = await db.read("SELECT payload FROM events WHERE kind='alert'")
            assert len(rows) == 1 and "private" not in rows[0][0]
            await s.close()
            probe.now += timedelta(hours=6)
            probe.error = None
            s = Scheduler(db, {MOCK_QUERY: probe}, clock=probe.clock)
            await s.start()
            assert (await s.refresh(MOCK_QUERY, Priority.SCAN, startup=True)).status == "paused"
            assert (await s.refresh(MOCK_QUERY, Priority.MANUAL)).status == "paused"
            assert (await s.refresh(MOCK_QUERY, Priority.SCAN)).status == "paused"
            assert len(probe.calls) == 1
            assert (await s.probe(MOCK_QUERY)).status == "published"
        finally:
            await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [AdapterError(status_code=403), AdapterError(captcha=True)])
async def test_account_auth_failure_isolated_and_persistent(
    tmp_path: Path, failure: AdapterError
) -> None:
    probe = Probe()
    a = replace(MOCK_QUERY, credential_scope="a")
    sibling = replace(a, endpoint="price")
    b = replace(a, credential_scope="b")
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, dict.fromkeys([a, sibling, b], probe), clock=probe.clock)
        await s.start()
        try:
            assert (await s.refresh(sibling)).status == "published"
            probe.error = failure
            await s.refresh(a)
            probe.error = None
            assert (await s.refresh(sibling, Priority.MANUAL)).status == "paused"
            assert not (await db.snapshot(source_id(sibling)))[1]
            assert (await s.refresh(b)).status == "published"
            assert (await s.health.get(scope_of(sibling))).auth_status == "invalid"
        finally:
            await s.close()
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, {sibling: probe}, clock=probe.clock)
        await s.start()
        try:
            assert (await s.refresh(sibling, Priority.SCAN, startup=True)).status == "paused"
            s.resume(sibling)
            assert (await s.refresh(sibling)).status == "published"
        finally:
            await s.close()


@pytest.mark.asyncio
async def test_incomplete_and_stale_snapshots(tmp_path: Path) -> None:
    probe = Probe()
    source = source_id(MOCK_QUERY)
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, {MOCK_QUERY: probe}, clock=probe.clock)
        await s.start()
        try:
            await s.refresh(MOCK_QUERY)
            version, valid, items = await db.snapshot(source)
            assert valid and len(items) == 4 and items[0].raw_price == Decimal("1.50")
            assert items[2].extra_costs.one_off_cost is None
            assert (
                '"raw_price": 1500000'
                in (await db.read("SELECT payload FROM offers WHERE position=0"))[0][0]
            )
            probe.partial = True
            assert (await s.refresh(MOCK_QUERY)).status == "unknown"
            assert await db.snapshot(source) == (version, False, items)
            assert (await s.health.get(scope_of(MOCK_QUERY))).status == "yellow"
            assert await db.save_snapshot(source, version + 2, items)
            assert not await db.save_snapshot(source, version + 1, ())
            assert await db.snapshot(source) == (version + 2, True, items)
        finally:
            await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [10**100, 30 * 86400 + 1])
async def test_extreme_retry_is_paused(tmp_path: Path, delay: int) -> None:
    probe = Probe()
    probe.error = AdapterError(status_code=429, retry_after_seconds=delay)
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, {MOCK_QUERY: probe}, clock=probe.clock)
        await s.start()
        try:
            result = await s.refresh(MOCK_QUERY)
            assert result.retry_at and result.retry_at > probe.now + timedelta(days=30)
            if delay == 10**100:
                assert result.retry_at == datetime.max.replace(tzinfo=UTC)
            assert (await s.refresh(MOCK_QUERY)).status == "paused"
            assert await db.read("SELECT 1 FROM events WHERE kind='alert'")
            await s.close()
            probe.now += timedelta(days=32)
            probe.error = None
            s = Scheduler(db, {MOCK_QUERY: probe}, clock=probe.clock)
            await s.start()
            assert (await s.refresh(MOCK_QUERY, Priority.SCAN, startup=True)).status == "paused"
            assert (await s.refresh(MOCK_QUERY, Priority.MANUAL)).status == "paused"
            assert len(probe.calls) == 1
            if delay != 10**100:
                assert (await s.probe(MOCK_QUERY)).status == "published"
        finally:
            await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [10, 720])
async def test_partial_outage_and_rate_limit_deadlines(tmp_path: Path, delay: int) -> None:
    probe = Probe()
    probe.partial = True
    q = MOCK_QUERY
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, {q: probe}, clock=probe.clock)
        await s.start()
        try:
            for _ in range(3):
                failure = await s.refresh(q, Priority.SCAN)
                assert failure.retry_at
                probe.now = failure.retry_at
            assert (await s.health.get(scope_of(q))).last_failure == "partial"
            probe.partial = False
            probe.error = AdapterError(status_code=429, retry_after_seconds=delay)
            limited = await s.refresh(q, Priority.SCAN)
            assert limited.retry_at and limited.retry_at >= probe.now + timedelta(seconds=delay)
            assert len(await db.read("SELECT 1 FROM events WHERE kind='alert'")) == 2
            before = len(probe.calls)
            await s.close()
            probe.error = None
            probe.now += timedelta(seconds=delay - 1)
            s = Scheduler(db, {q: probe}, clock=probe.clock)
            await s.start()
            assert (await s.refresh(q, Priority.SCAN, startup=True)).status == "paused"
            assert (await s.refresh(q, Priority.MANUAL)).status == "paused"
            assert len(probe.calls) == before
            probe.now += timedelta(seconds=1)
            if delay == 10:
                assert (await s.refresh(q, Priority.SCAN)).status == "paused"
            assert (await s.refresh(q, Priority.MANUAL)).status == "published"
            assert len(probe.calls) == before + 1
        finally:
            await s.close()


@pytest.mark.asyncio
async def test_soft_red_replaces_historical_schema_error_after_success(tmp_path: Path) -> None:
    probe = Probe()
    q = MOCK_QUERY
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(db, {q: probe}, clock=probe.clock)
        await s.start()
        try:
            probe.error = AdapterError(status_code=200)
            await s.refresh(q)
            probe.now += timedelta(hours=1)
            probe.error = None
            assert (await s.probe(q)).status == "published"
            probe.error = TimeoutError()
            for _ in range(3):
                probe.now += timedelta(seconds=10)
                await s.refresh(q, Priority.SCAN)
            state = await s.health.get(scope_of(q))
            assert state.status == "red" and state.schema_error_count == 1
            assert state.last_failure == "transport"
            before = len(probe.calls)
            probe.error = None
            results = await asyncio.gather(
                s.refresh(q, Priority.WISHLIST), s.refresh(q, Priority.MANUAL)
            )
            assert all(r.status == "published" for r in results) and len(probe.calls) == before + 1
        finally:
            await s.close()


@pytest.mark.asyncio
async def test_scope_fairness_and_worker_survival(tmp_path: Path) -> None:
    slow, fast = Probe(), Probe()
    slow.release.clear()
    qs = [replace(MOCK_QUERY, credential_scope="account", region=str(i)) for i in range(4)]
    async with Writer(tmp_path / "db") as db:
        s = Scheduler(
            db, {**dict.fromkeys(qs, slow), MOCK_QUERY: fast}, workers=2, clock=slow.clock
        )
        await s.start()
        try:
            jobs = [asyncio.create_task(s.refresh(q, Priority.SCAN)) for q in qs]
            await slow.entered.wait()
            async with asyncio.timeout(3):
                assert (await s.refresh(MOCK_QUERY, Priority.PROTECTION)).status == "published"
            assert len(slow.calls) == 1
            slow.release.set()
            await asyncio.gather(*jobs)
        finally:
            await s.close()

        class OnceCancelled(Probe):
            cancel = True

            async def fetch_offers(self, query: OfferQuery) -> OfferPage:
                if self.cancel:
                    self.cancel = False
                    raise asyncio.CancelledError
                return await super().fetch_offers(query)

        s = Scheduler(db, {MOCK_QUERY: OnceCancelled()}, workers=1, clock=slow.clock)
        await s.start()
        try:
            with pytest.raises(RuntimeError, match="cancelled"):
                await s.refresh(MOCK_QUERY)
            async with asyncio.timeout(2):
                assert (await s.refresh(MOCK_QUERY)).status == "published"
        finally:
            await s.close()

"""Offline R2 core regressions. All SQLite files live under pytest tmp_path."""

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery
from gpu_radar.config import Settings
from gpu_radar.core.models import GPUOffer, Intent
from gpu_radar.core.scheduler import Scheduler, scope_of, source_id
from gpu_radar.db.writer import Writer, event, pack, stamp
from gpu_radar.main import MOCK_QUERY, MockAdapter, Runtime, create_app
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification, NotificationChannel
from gpu_radar.notifier.queue import Limit

NOW = datetime(2026, 12, 25, 23, 55, tzinfo=UTC)
H = timedelta(hours=1)
SOURCE = source_id(MOCK_QUERY)
ITEM = Intent(intent_id="watch", gpu_model_norm="A30", gpu_count=1, runtime_minutes=60)


def quote(at: datetime, price: str = "2", **updates: object) -> GPUOffer:
    return GPUOffer.model_validate(
        {
            "provider": "mock",
            "region": "local",
            "product": MOCK_QUERY.product,
            "offer_id": "card",
            "config_hash": "config",
            "gpu_model_norm": "A30",
            "gpu_count": 1,
            "billing_type": "on_demand",
            "price_basis": "per_gpu",
            "raw_price": price,
            "access_mode": "PUBLIC",
            "stock_level": "S2",
            "price_level": "P2",
            "availability": "available",
            "fetched_at": at,
            "stock_expires_at": at + 4 * H,
            "price_expires_at": at + 4 * H,
            "extra_costs": {
                "included_items": ["disk_cost", "network_cost", "image_cost", "one_off_cost"]
            },
            **updates,
        }
    )


class Source(MockAdapter):
    def __init__(self, *offers: GPUOffer) -> None:
        self.now = NOW
        self.items = offers
        self.gate = asyncio.Event()
        self.gate.set()
        self.fail = False
        super().__init__(lambda: self.now)

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        await self.gate.wait()
        if self.fail:
            raise AdapterError(status_code=502)
        return OfferPage(offers=self.items)


class Sink(NotificationChannel):
    def __init__(self, group: DeliveryGroup = DeliveryGroup.WECHAT) -> None:
        self.kind = group
        self.messages: list[str] = []

    @property
    def group(self) -> DeliveryGroup:
        return self.kind

    @property
    def channel(self) -> str:
        return self.kind.value

    async def send(self, message: Notification) -> bool:
        self.messages.append(message.body)
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["sent", "unknown", "sending", "error"])
@pytest.mark.parametrize("by_age", [True, False])
async def test_active_receipt_survives_prune_and_restart(
    tmp_path: Path, state: str, by_age: bool
) -> None:
    phone, desktop = Sink(), Sink(DeliveryGroup.DESKTOP)
    plan = DeliveryPlan(desktop=desktop, wechat_primary=phone)
    cfg = Settings(data_dir=tmp_path)
    source = Source(quote(NOW))
    for restart in (False, True):
        if restart:
            # A quota-deferred group remains due at the next local midnight.
            source.now += timedelta(days=1)
            source.items = (quote(source.now, "1"),)
        app = create_app(
            cfg,
            adapters={MOCK_QUERY: source},
            clock=source.clock,
            delivery_plan=plan,
            limits={} if restart else {"desktop": Limit(0)},
        )
        async with app.router.lifespan_context(app):
            rt: Runtime = app.state.runtime
            db = rt.db
            assert rt.queue
            if not restart:
                assert await rt.save(ITEM, False)
                await rt.queue.drain()
                assert len(phone.messages) == 1 and not desktop.messages
                await db.transaction(
                    ("UPDATE notifications SET status=? WHERE channel='wechat'", (state,))
                )
                source.now += timedelta(days=8) if by_age else H
                source.items = (quote(source.now, "1"),)
                await rt.refresh()
                await db.transaction(
                    event("snapshot", {}, source.now), event("snapshot", {}, source.now)
                )
                await db.prune_history(source.now, max_events=20_000 if by_age else 1)
                await rt.check_intents()
                assert len(await db.read("SELECT event_id FROM active_hit_receipts")) == 1
            else:
                await rt.queue.drain()
                assert len(phone.messages) == len(desktop.messages) == 1
                assert "预计 1 元" in desktop.messages[0]
                assert len(await db.read("SELECT 1 FROM notifications WHERE channel='wechat'")) == 1
                assert await db.delete_intent(ITEM.intent_id)
                await db.prune_history(source.now + timedelta(days=9))
                assert not await db.read("SELECT 1 FROM active_hit_receipts")
                if state in {"sent", "error"}:
                    assert not await db.read("SELECT 1 FROM notifications WHERE channel='wechat'")


@pytest.mark.asyncio
@pytest.mark.parametrize("send_early", [True, False])
async def test_slow_source_and_late_best(
    tmp_path: Path, send_early: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = {replace(MOCK_QUERY, region=str(i)): Source() for i in range(5)}
    slow = list(sources.values())[-1]
    sink = Sink()
    app = create_app(
        Settings(data_dir=tmp_path),
        adapters=sources,
        clock=slow.clock,
        delivery_plan=DeliveryPlan(desktop=None, wechat_primary=sink),
        limits={} if send_early else {"wechat": Limit(0)},
    )
    async with app.router.lifespan_context(app):
        rt: Runtime = app.state.runtime
        assert rt.queue and await rt.save(ITEM, False)
        for idx, src in enumerate(sources.values()):
            src.items = (quote(NOW, str(5 - idx)),)
        slow.gate.clear()
        enqueued = asyncio.Event()
        wake = rt.queue.wake

        def signal() -> None:
            wake()
            enqueued.set()

        monkeypatch.setattr(rt.queue, "wake", signal)
        job = asyncio.create_task(rt.refresh())
        try:
            async with asyncio.timeout(2):
                await enqueued.wait()
                await rt.queue.drain()
            assert not job.done()
            assert len(sink.messages) == int(send_early)
        finally:
            slow.gate.set()
            results = await job
        assert len(results) == 5
        rt.queue.limits = {}
        await rt.queue.drain()
        assert len(sink.messages) == 1
        assert ("预计 2 元" if send_early else "预计 1 元") in sink.messages[0]
        hit = await rt.db.read("SELECT payload FROM matches JOIN events USING(event_id)")
        assert json.loads(hit[0][0])["cost_micro"] == 1_000_000
        await rt.refresh()
        await rt.queue.drain()
        assert len(sink.messages) == 1


@pytest.mark.asyncio
async def test_storage_error_does_not_skip_matching(tmp_path: Path) -> None:
    bad = replace(MOCK_QUERY, region="broken")
    fast, broken = Source(), Source()
    sink = Sink()
    app = create_app(
        Settings(data_dir=tmp_path),
        adapters={MOCK_QUERY: fast, bad: broken},
        clock=fast.clock,
        delivery_plan=DeliveryPlan(desktop=None, wechat_primary=sink),
    )
    async with app.router.lifespan_context(app):
        rt: Runtime = app.state.runtime
        assert rt.queue and await rt.save(ITEM, False)
        fast.items = (quote(NOW),)
        broken.items = (quote(NOW, "1"),)
        await rt.db.transaction(
            (
                "CREATE TRIGGER reject_one BEFORE INSERT ON offers WHEN NEW.source='"
                + source_id(bad)
                + "' BEGIN SELECT RAISE(ABORT,'offline'); END",
                (),
            )
        )
        assert [r.status for r in await rt.refresh()] == ["published", "error"]
        assert (await rt.scheduler.health.get(scope_of(bad))).status == "yellow"
        await rt.queue.drain()
        assert len(sink.messages) == 1 and "预计 2 元" in sink.messages[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("case", ["price", "new_sold", "conflict"])
async def test_same_evidence_for_board_trend_and_match(
    tmp_path: Path, reverse: bool, case: str
) -> None:
    first = quote(NOW - H if case == "new_sold" else NOW, "1")
    second = quote(NOW) if case == "price" else quote(NOW, availability="unavailable")
    src = Source(*((second, first) if reverse else (first, second)))
    app = create_app(Settings(data_dir=tmp_path), adapters={MOCK_QUERY: src}, clock=src.clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
        ) as client,
    ):
        rt: Runtime = app.state.runtime
        assert len((await rt.db.snapshot(SOURCE))[2]) == 1
        src.now += H
        board = (await client.get("offers")).json()
        trend = (
            await client.get("history", params={"source": SOURCE, "config_hash": "config"})
        ).json()
        (row,) = board["live"] + board["reference"] + board["unranked"]
        current = "1.000000" if case == "price" else None
        assert row["deal"]["current_price"] == current == trend["deal"]["current_price"]
        assert (
            row["availability"]
            == {
                "price": "available",
                "new_sold": "unavailable",
                "conflict": "unknown",
            }[case]
        )
        match = await rt.board.match(ITEM)
        if case == "price":
            assert match and match.offer.raw_price == Decimal(1)
            assert trend["intervals"][0]["price"] == current
        else:
            assert match is None and not board["live"]
            if case == "conflict":
                assert not trend["intervals"]
            else:
                assert trend["intervals"][0]["availability"] == "unavailable"


async def history_rows(db: Writer) -> list[tuple[str, str, int]]:
    return [
        (row[0], row[1], row[2])
        for row in await db.read(
            "SELECT starts_at,ends_at,price_micro FROM price_intervals ORDER BY starts_at"
        )
    ]


@pytest.mark.asyncio
async def test_equal_amount_unit_roundtrip_and_same_instant(tmp_path: Path) -> None:
    key = SOURCE, "config"
    async with Writer(tmp_path / "db") as db:
        for version, offset in enumerate((0, 1, 2), 1):
            at = NOW + offset * H
            item = quote(at)
            if offset == 1:
                item = quote(
                    at,
                    price_basis="package",
                    package_terms={"package_duration": 30, "package_price": "2"},
                )
            assert await db.save_snapshot(SOURCE, version, (item,), observed_at=at)
            view = await db.market((SOURCE,), since=NOW - H)
            assert view.units[key] == ("cny_per_package" if offset == 1 else "cny_per_hour")
            (segment,) = view.history[key]
            assert segment.start == at and segment.price == Decimal(2)
        assert await db.save_snapshot(SOURCE, 4, (quote(NOW + 2 * H, "3"),))
        expected = [
            (stamp(NOW), stamp(NOW + H), 2_000_000),
            (stamp(NOW + H), stamp(NOW + 2 * H), 2_000_000),
            (stamp(NOW + 2 * H), stamp(NOW + 6 * H), 3_000_000),
        ]
        assert await history_rows(db) == expected
        assert not await db.save_snapshot(SOURCE, 5, (quote(NOW + H, "1"),))
        assert not await db.save_snapshot(SOURCE, 6, (), observed_at=NOW)
        assert not await db.save_snapshot(SOURCE, 7, (quote(NOW, "1"),), observed_at=NOW + 3 * H)
        assert await history_rows(db) == expected
        at = NOW + 2 * H
        bundle = quote(
            at,
            price_basis="package",
            package_terms={"package_duration": 60, "package_price": "3"},
            stock_expires_at=at + H,
            price_expires_at=at + H,
        )
        assert await db.save_snapshot(SOURCE, 8, (bundle,))
        assert (await history_rows(db))[-1] == (stamp(at), stamp(at + H), 3_000_000)
        assert await db.save_snapshot(SOURCE, 9, (quote(at, "3"),))
        latest = await db.market((SOURCE,), since=NOW - H)
        assert latest.units[key] == "cny_per_hour"
        assert len(latest.history[key]) == 1 and latest.history[key][0].start == at


@pytest.mark.asyncio
async def test_clock_quarantine_across_restart_and_recovery(tmp_path: Path) -> None:
    path = tmp_path / "clock"
    src = Source(quote(NOW))
    jump = NOW + 2 * H
    async with Writer(path) as db:
        assert await db.save_snapshot(SOURCE, 1, src.items, observed_at=NOW)
        src.now = jump
        src.items = (
            quote(
                jump,
                "1",
                price_basis="package",
                package_terms={"package_duration": 30, "package_price": "2"},
            ),
        )
        sched = Scheduler(db, {MOCK_QUERY: src}, clock=src.clock)
        await sched.start()
        try:
            assert (await sched.refresh(MOCK_QUERY)).status == "published"
        finally:
            await sched.close()
        expected = await history_rows(db)
    async with Writer(path) as db:
        sched = Scheduler(db, {MOCK_QUERY: src}, clock=src.clock)
        await sched.start()
        try:
            src.now = NOW + H
            for src.fail in (False, True):
                result = await sched.refresh(MOCK_QUERY)
                assert result.status == "clock_anomaly" and result.retry_at == jump
                assert not (await db.snapshot(SOURCE))[1]
                assert (await sched.health.get(scope_of(MOCK_QUERY))).status == "yellow"
                assert await history_rows(db) == expected
            src.fail = False
            src.now = jump
            assert (await sched.refresh(MOCK_QUERY)).status == "published"
            assert await history_rows(db) == expected
            src.now = jump + H
            src.items = (quote(src.now, "4"),)
            assert (await sched.refresh(MOCK_QUERY)).status == "published"
            assert (await sched.health.get(scope_of(MOCK_QUERY))).status == "green"
            view = await db.market((SOURCE,), since=NOW - H)
            (row,) = view.history[SOURCE, "config"]
            assert row.start == src.now and row.price == Decimal(4)
            assert view.offers[0][2] and view.offers[0][3].raw_price == row.price
        finally:
            await sched.close()


@pytest.mark.asyncio
async def test_legacy_watermark_preserves_existing_history(tmp_path: Path) -> None:
    path = tmp_path / "legacy"
    async with Writer(path) as db:
        assert await db.save_snapshot(SOURCE, 1, (quote(NOW),))
        await db.transaction(
            ("INSERT INTO offers VALUES(?,?,?)", (SOURCE, 1, pack(quote(NOW, "3")))),
            (
                "INSERT INTO price_intervals SELECT ?, 'legacy-' || key, ?, ?, value, 'available' "
                "FROM json_each(?)",
                (SOURCE, stamp(NOW - H), stamp(NOW), json.dumps(list(range(1450)))),
            ),
        )
        old = await history_rows(db)
        assert len(old) == 1451
    # Simulate an old database by renaming the new table in this isolated fixture.
    conn = sqlite3.connect(path)
    try:
        conn.execute("ALTER TABLE source_observations RENAME TO ignored_observations")
    finally:
        conn.close()
    async with Writer(path) as db:
        assert not await db.save_snapshot(SOURCE, 2, (quote(NOW - H),))
        assert await history_rows(db) == old
        market = await db.market((SOURCE,))
        assert len(market.offers) == 1 and market.offers[0][3].raw_price == Decimal("2")


def test_offer_label_and_card_boundaries() -> None:
    note = "含系统盘" * 64
    valid = quote(NOW, disk_note=note, gpu_count=1024)
    assert valid.disk_note == note and valid.gpu_count == 1024
    with pytest.raises(ValidationError, match="disk_note"):
        quote(NOW, disk_note=note + "长")
    with pytest.raises(ValidationError, match="gpu_model_norm"):
        quote(NOW, gpu_model_norm="X" * 257)
    with pytest.raises(ValidationError, match="gpu_count"):
        quote(NOW, gpu_count=1025)
    with pytest.raises(ValidationError, match="gpu_count"):
        Intent.model_validate({**ITEM.model_dump(), "gpu_count": 1025})


@pytest.mark.asyncio
@pytest.mark.parametrize("paged", [True, False])
async def test_raw_offer_cap_preserves_complete_snapshot(tmp_path: Path, paged: bool) -> None:
    class PagedSource(Source):
        async def fetch_offers(self, query: OfferQuery) -> OfferPage:
            if not paged:
                return OfferPage(offers=self.items)
            if query.page is None:
                return OfferPage(offers=self.items[:1], next_page="last")
            return OfferPage(offers=self.items[1:])

    other = replace(MOCK_QUERY, region="healthy")
    capped = PagedSource(quote(NOW), quote(NOW, config_hash="second"))
    healthy = Source(quote(NOW))
    async with Writer(tmp_path / "cap") as db:
        sched = Scheduler(
            db, {MOCK_QUERY: capped, other: healthy}, clock=capped.clock, max_offers_per_source=2
        )
        await sched.start()
        try:
            assert (await sched.refresh(MOCK_QUERY)).status == "published"
            version, valid, previous = await db.snapshot(SOURCE)
            assert valid and len(previous) == 2
            capped.now += H
            # Three raw rows, even though deduplication would leave only two.
            changed = quote(capped.now, "1")
            capped.items = (changed, quote(capped.now, config_hash="new"), changed)
            healthy.items = (quote(capped.now, "4"),)
            failed, ok = await asyncio.gather(sched.refresh(MOCK_QUERY), sched.refresh(other))
            assert failed.status == "unknown" and ok.status == "published"
            assert await db.snapshot(SOURCE) == (version, False, previous)
            state = await sched.health.get(scope_of(MOCK_QUERY))
            assert state.schema_error_count == 1 and state.status == "red"
            _, other_valid, rows = await db.snapshot(source_id(other))
            assert other_valid and rows[0].raw_price == Decimal(4)
            market = await db.market((SOURCE,), since=NOW)
            assert set(market.history) == {(SOURCE, "config"), (SOURCE, "second")}
            for segments in market.history.values():
                assert len(segments) == 1 and segments[0].end == capped.now
        finally:
            await sched.close()

"""Offline regressions for history reads, SSE retention and delivery health."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import Request

from gpu_radar.config import Settings
from gpu_radar.core.history import PriceInterval, evaluate_deal, normalize_intervals
from gpu_radar.core.models import Availability
from gpu_radar.core.scheduler import source_id
from gpu_radar.db import writer
from gpu_radar.db.writer import MarketWindow, Writer, event, stamp
from gpu_radar.main import MOCK_QUERY, MockAdapter, Runtime, create_app
from gpu_radar.notifier.base import DeliveryGroup, DeliveryPlan, Notification, NotificationChannel
from gpu_radar.web.routes import Filters, _deal, _stream  # pyright: ignore[reportPrivateUsage]

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
H = timedelta(hours=1)
AVAILABLE = Availability.AVAILABLE
SOURCE = source_id(MOCK_QUERY)
SCHEMA = Path(writer.__file__).with_name("schema.sql").read_text(encoding="utf-8")


def test_absent_config_cleanup_plans() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        actions = writer._history_sql(SOURCE, (), NOW)  # pyright: ignore[reportPrivateUsage]
        for (sql, args), bound in zip(actions, ("starts", "ends"), strict=True):
            details = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, args)]
            assert any(
                f"ix_price_intervals_source_{bound} (source=? AND {bound}_at>" in step
                for step in details
            ), details


@pytest.mark.asyncio
async def test_filtered_listings_read_only_matching_series(tmp_path: Path) -> None:
    adapter = MockAdapter(lambda: NOW)
    app = create_app(Settings(data_dir=tmp_path), adapters={MOCK_QUERY: adapter}, clock=lambda: NOW)
    async with app.router.lifespan_context(app):
        runtime: Runtime = app.state.runtime
        db = runtime.db
        offer = (await adapter.fetch_offers(MOCK_QUERY)).offers[0]
        offers = tuple(
            offer.model_copy(
                update={
                    "config_hash": key,
                    "offer_id": key,
                    "gpu_model_norm": model,
                    "gpu_count": count,
                    "same_host": True,
                }
            )
            for key, model, count in (
                ("one", "Straße", 1),
                ("two", "Straße", 2),
                ("other", "A30", 1),
            )
        )
        assert await db.save_snapshot(SOURCE, 100, offers)
        since = NOW - 168 * H
        assert len((await db.market((SOURCE,), since=since)).history) == 3
        filtered = await db.market((SOURCE,), since=since, gpu_model="STRASSE", gpu_count=1)
        assert set(filtered.history) == set(filtered.units) == {(SOURCE, "one")}
        with patch.object(db, "market", wraps=db.market) as batch:
            rows = await runtime.board.listings(
                Filters(gpu_model="STRASSE", gpu_count=1), include_deals=True
            )
            batch.assert_awaited_once_with((SOURCE,), since=since, gpu_model="STRASSE", gpu_count=1)
        assert [row.offer.config_hash for row in rows] == ["one"]


@pytest.mark.asyncio
async def test_dense_month_single_normalization(tmp_path: Path) -> None:
    minute = timedelta(minutes=1)
    start = NOW - 720 * H
    rows = [
        PriceInterval(start + i * minute, start + (i + 1) * minute, AVAILABLE, Decimal(1 + i % 2))
        for i in range(43200)
    ]
    normalized = normalize_intervals(rows, start=start, end=NOW)
    expected = evaluate_deal(rows, current_price=Decimal(1), now=NOW, window=720 * H)
    assert expected == evaluate_deal(
        normalized, current_price=Decimal(1), now=NOW, window=720 * H, normalized=True
    )
    expected_json = _deal(rows, NOW, 720, None, "cny_per_hour")
    app = create_app(Settings(data_dir=tmp_path), mock=True, clock=lambda: NOW)
    async with app.router.lifespan_context(app):
        runtime: Runtime = app.state.runtime
        market = MarketWindow([], {(SOURCE, "dense"): rows}, {})
        with (
            patch.object(runtime.db, "market", return_value=market),
            patch("gpu_radar.web.routes.normalize_intervals", wraps=normalize_intervals) as sweep,
            patch("gpu_radar.core.history.normalize_intervals", side_effect=AssertionError),
        ):
            trend = await runtime.board.trend(SOURCE, "dense", 720)
        assert sweep.call_count == 1
        assert trend["truncated"] and trend["deal"] == expected_json


@pytest.mark.parametrize("gap", ["query", "price", "exact"])
def test_gate_flags_keep_microsecond_precision(gap: str) -> None:
    start = NOW - 10 * H
    stop = start + 8 * H - timedelta(microseconds=int(gap != "exact"))
    rows = [
        PriceInterval(start, start + 4 * H, AVAILABLE, Decimal(2)),
        PriceInterval(start + 4 * H, stop, AVAILABLE, Decimal(1)),
    ]
    if gap == "price":
        rows.append(PriceInterval(stop, NOW, AVAILABLE))
    deal = _deal(rows, NOW, 10, Decimal(1), "cny_per_hour")
    assert deal["query_coverage"] == ("1.0000" if gap == "price" else "0.8000")
    assert deal["price_coverage"] == ("0.8000" if gap == "price" else "1.0000")
    assert deal["query_coverage_ok"] is (gap != "query")
    assert deal["price_coverage_ok"] is (gap != "price")
    assert deal["priced_duration_ok"] is True
    assert deal["is_good_deal"] is (gap == "exact")
    assert deal["reasons"] == (() if gap == "exact" else (f"low_{gap}_coverage",))


def test_no_available_time_fails_price_and_duration() -> None:
    result = _deal(
        [PriceInterval(NOW - 10 * H, NOW, Availability.UNAVAILABLE)], NOW, 10, None, "cny_per_hour"
    )
    assert result["query_coverage_ok"] and not result["price_coverage_ok"]
    assert not result["priced_duration_ok"] and not result["is_good_deal"]


NOTICE = (
    "INSERT INTO notifications(event_id,recipient_id,channel,group_name,priority,"
    "message,status,due) VALUES(?,'local',?,?,'P1','{}',?,?)"
)


@pytest.mark.asyncio
async def test_retention_protected_rows_and_atomic_rollback(tmp_path: Path) -> None:
    old = NOW - 200 * H
    async with Writer(tmp_path / "db") as db:
        await db.transaction(
            event("snapshot", {}, old, "expired"),
            event("snapshot", {}, old, "pending"),
            event("intent_hit", {"series_id": "same"}, old, "receipt"),
            event("intent_hit", {"series_id": "same"}, old, "current"),
            ("INSERT INTO intents VALUES('i','A30',NULL,1,60,NULL,1)", ()),
            ("INSERT INTO matches VALUES('i','target','current')", ()),
            (NOTICE, ("pending", "wx", "wechat", "pending", stamp(old))),
            (NOTICE, ("receipt", "wx", "wechat", "sent", stamp(old))),
            (
                "CREATE TRIGGER block_watermark BEFORE INSERT ON retention_state "
                "BEGIN SELECT RAISE(ABORT,'blocked'); END",
                (),
            ),
        )
        with pytest.raises(sqlite3.IntegrityError, match="blocked"):
            await db.prune_history(NOW)
        assert await db.pruned_seq() == 0
        assert len(await db.read("SELECT seq FROM events")) == 4
        await db.transaction(("DROP TRIGGER block_watermark", ()))
        assert await db.prune_history(NOW) == 1
        assert await db.pruned_seq() == 1
        assert [row[0] for row in await db.read("SELECT seq FROM events ORDER BY seq")] == [2, 3, 4]
        await db.transaction(event("snapshot", {}, NOW), event("snapshot", {}, NOW))
        assert await db.prune_history(NOW, max_events=1) == 1
        assert await db.pruned_seq() == 5


@pytest.mark.asyncio
async def test_stream_prune_between_pages_and_reconnect(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path), clock=lambda: NOW)
    async with app.router.lifespan_context(app):
        runtime: Runtime = app.state.runtime
        db = runtime.db
        await db.transaction(
            *(event("snapshot", {}, NOW if i > 105 else NOW - 200 * H) for i in range(1, 207))
        )
        request = Mock(spec=Request)
        request.is_disconnected = AsyncMock(side_effect=[False, False, False, True])
        stream = _stream(request, runtime.board, 1, False, 206)
        first = [await anext(stream) for _ in range(100)]
        assert await db.prune_history(NOW) == 105
        rest = [part async for part in stream]
        resync = [part for part in rest if part.startswith("event: resync")]
        assert len(resync) == 1
        assert json.loads(resync[0].split("data: ")[1]) == {
            "reason": "cursor_pruned",
            "min_seq": 105,
        }
        ids = [int(s.splitlines()[0][4:]) for s in first + rest if s.startswith("id: ")]
        assert ids == [*range(2, 102), *range(106, 207)]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            replay = await client.get(
                "/api/v1/events/stream?once=true", headers={"Last-Event-ID": "101"}
            )
            assert replay.text.count("event: resync") == 1
            assert "id: 106\n" in replay.text and "id: 205\n" in replay.text


@pytest.mark.asyncio
async def test_legacy_schema_migrates_twice_without_fake_acceptance(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(SCHEMA.replace(", accepted_at TEXT", ""))
        old.execute("DROP INDEX ix_price_intervals_source_starts")
        old.execute("DROP INDEX ix_price_intervals_source_ends")
        old.execute(NOTICE, ("legacy", "wx", "wechat", "sent", stamp(NOW)))
        old.execute(
            "INSERT INTO price_intervals VALUES('s','k',?,?,1000000,'available')",
            (stamp(NOW - H), stamp(NOW)),
        )
        old.commit()
    for _ in range(2):
        async with Writer(path) as db:
            rows = await db.read("SELECT event_id,status,accepted_at FROM notifications")
            assert [tuple(row) for row in rows] == [("legacy", "sent", None)]
            assert (await db.notification_stats())["wechat"]["accepted"] is None
            assert (await db.read("SELECT price_micro FROM price_intervals"))[0][0] == 1000000
            indexes = await db.read("SELECT name FROM sqlite_master WHERE type='index'")
            assert {"ix_price_intervals_source_starts", "ix_price_intervals_source_ends"} <= {
                row[0] for row in indexes
            }


class Sink(NotificationChannel):
    def __init__(self, group: DeliveryGroup) -> None:
        self._group = group

    @property
    def channel(self) -> str:
        return self.group.value

    @property
    def group(self) -> DeliveryGroup:
        return self._group

    async def send(self, message: Notification) -> bool:
        if self.group == DeliveryGroup.WECHAT:
            raise TimeoutError
        return True


@pytest.mark.asyncio
async def test_health_per_group_delivery(tmp_path: Path) -> None:
    config = Settings(data_dir=tmp_path)
    app = create_app(config, mock=True, clock=lambda: NOW)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
        ) as client,
    ):
        for group in (await client.get("health")).json()["notifications"].values():
            assert not group["configured"] and not group["enabled"]
            assert (
                group["delivery_state"] == "not_configured" and group["queue_status"] == "disabled"
            )
            assert group["last_accepted_at"] is None and group["banner_visibility"] == "unknown"
    plan = DeliveryPlan(
        desktop=Sink(DeliveryGroup.DESKTOP), wechat_primary=Sink(DeliveryGroup.WECHAT)
    )
    app = create_app(config, mock=True, clock=lambda: NOW, delivery_plan=plan)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1/api/v1/"
        ) as client,
    ):
        runtime: Runtime = app.state.runtime
        queue = runtime.queue
        assert queue is not None
        for group in (await client.get("health")).json()["notifications"].values():
            assert group["configured"] and group["enabled"] and group["reason"] == "ok"
            assert group["delivery_state"] == "idle" and group["queue_status"] == "running"
        intent = {"gpu_model_norm": "RTX4090", "gpu_count": 1, "runtime_minutes": 120}
        assert (await client.post("intents", json=intent)).status_code == 201
        await queue.drain()
        groups = (await client.get("health")).json()["notifications"]
        desktop = groups["desktop"]
        assert desktop["last_accepted_at"] == stamp(NOW)
        assert desktop["delivery_state"] == "accepted" and desktop["banner_visibility"] == "unknown"
        phone = groups["wechat"]
        assert phone["last_accepted_at"] is None and phone["unknown_count"] == 1
        assert phone["delivery_state"] == "degraded" and phone["queue_status"] == "running"
        await runtime.db.transaction(
            (NOTICE, ("malformed", "wechat", "wechat", "pending", stamp(NOW))),
            *(
                (NOTICE, (s, "wechat", "wechat", s, stamp(NOW + H)))
                for s in ("pending", "waiting", "sending", "failed")
            ),
        )
        await queue.drain()
        groups = (await client.get("health")).json()["notifications"]
        assert groups["desktop"] == desktop
        phone = groups["wechat"]
        assert phone["queue_status"] == "degraded" and phone["delivery_state"] == "degraded"
        assert phone["pending_count"] == 3 and phone["error_count"] == 2
        assert phone["unknown_count"] == 1 and phone["banner_visibility"] == "unknown"

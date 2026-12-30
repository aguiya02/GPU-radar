"""Snapshot merge and legacy relay schema contracts, using temporary databases."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gpu_radar.adapters.base import OfferPage, OfferQuery
from gpu_radar.core.scheduler import Scheduler, source_id
from gpu_radar.db.writer import Writer, stamp
from gpu_radar.main import MOCK_QUERY, MockAdapter


@pytest.mark.asyncio
async def test_migrate_old_relay_check_once(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE relay_sessions(
                provider TEXT, account_alias TEXT, source_origin TEXT, cookie_count INTEGER,
                header_names TEXT,status TEXT CHECK(status IN
                    ('unconfigured','synced_standby','active','circuit_open')),
                synced_at TEXT,last_error_reason TEXT,last_error_at TEXT,
                PRIMARY KEY(provider,account_alias));
            INSERT INTO relay_sessions VALUES('autodl','previous','https://autodl.com',
                1,'[]','circuit_open',NULL,'auth',NULL);
            INSERT INTO relay_sessions VALUES('autodl','revoked','https://autodl.com',
                1,'[]','unconfigured',NULL,NULL,NULL);
        """)
    for expected in ("circuit_open", "revoke_pending"):
        async with Writer(path) as db:
            row, revoked = await db.relay_sessions()
            assert revoked["account_alias"] == "revoked" and revoked["status"] == "revoke_pending"
            assert row["account_alias"] == "previous" and row["status"] == expected
            assert row["last_error_reason"] == "auth" and row["probe_pending"] == 0
            await db.transaction(("UPDATE relay_sessions SET status='revoke_pending'", ()))


@pytest.mark.asyncio
@pytest.mark.parametrize("partial_page", [None, 1, 2])
async def test_snapshot_completeness_and_missing_quote_ttl(
    tmp_path: Path, partial_page: int | None
) -> None:
    now = datetime(2026, 12, 30, tzinfo=UTC)
    initial = now
    source = source_id(MOCK_QUERY)
    third = (
        (await MockAdapter(lambda: now).fetch_offers(MOCK_QUERY))
        .offers[0]
        .model_copy(update={"config_hash": "third", "offer_id": "third"})
    )

    class TwoPages(MockAdapter):
        async def fetch_offers(self, query: OfferQuery) -> OfferPage:
            page = 2 if query.page else 1
            rows = (await super().fetch_offers(query)).offers
            return OfferPage(
                offers=(rows[page - 1],),
                next_page="2" if page == 1 else None,
                complete=partial_page != page,
            )

    async with Writer(tmp_path / "quotes.sqlite3") as db:
        assert await db.save_snapshot(source, 1, (third,), observed_at=initial)
        scheduler = Scheduler(db, {MOCK_QUERY: TwoPages(lambda: now)}, clock=lambda: now)
        await scheduler.start()
        try:
            now += timedelta(minutes=1)
            result = await scheduler.refresh(MOCK_QUERY)
            assert result.status == "published" and result.complete is (partial_page is None)
            payload = (await db.read("SELECT payload FROM events WHERE kind='snapshot'"))[0][0]
            assert json.loads(payload)["complete"] is result.complete
            version, valid, rows = await db.snapshot(source)
            assert valid and version == 2
            assert len(rows) == (2 if result.complete else 3)
            if not result.complete:
                assert next(o for o in rows if o.config_hash == "third") == third
            cutoff = now if result.complete else third.stock_expires_at
            assert cutoff is not None
            for minutes in (1, 5):
                now += timedelta(minutes=minutes)
                await scheduler.refresh(MOCK_QUERY)
                intervals = await db.read(
                    "SELECT ends_at,availability FROM price_intervals "
                    "WHERE source=? AND config_hash='third'",
                    source,
                )
                assert [tuple(r) for r in intervals] == [(stamp(cutoff), "available")]
            assert len((await db.snapshot(source))[2]) == 2
        finally:
            await scheduler.close()


@pytest.mark.asyncio
async def test_partial_merge_cannot_reactivate_invalidated_snapshot(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    first, second = (await MockAdapter(lambda: now).fetch_offers(MOCK_QUERY)).offers[:2]
    async with Writer(tmp_path / "invalid.sqlite3") as db:
        assert await db.save_snapshot("s", 1, (first,), observed_at=now)
        await db.transaction(("UPDATE snapshots SET valid=0", ()))
        assert await db.save_snapshot("s", 2, (second,), observed_at=now, complete=False)
        assert await db.snapshot("s") == (2, True, (second,))

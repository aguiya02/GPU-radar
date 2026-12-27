"""Offline regression for atomic history, evidence, time-weighted deals and chart windows."""

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from gpu_radar.adapters.base import AdapterError, OfferPage, OfferQuery
from gpu_radar.config import Settings
from gpu_radar.core.history import history_price, quote_intervals
from gpu_radar.core.models import GPUOffer
from gpu_radar.core.scheduler import Scheduler, source_id
from gpu_radar.db.writer import Statement, Writer, stamp
from gpu_radar.main import MOCK_QUERY, MockAdapter, Runtime, create_app

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
H = timedelta(hours=1)
DAY = 24 * H
SOURCE = source_id(MOCK_QUERY)
BASE = "http://127.0.0.1:8765/api/v1/"
KEY = {"source": SOURCE, "config_hash": "test"}


def quote(
    at: datetime = NOW, amount: str | None = "2", key: str = "test", **updates: object
) -> GPUOffer:
    return GPUOffer.model_validate(
        {
            "provider": "mock",
            "region": "local",
            "product": "mock-gpu",
            "offer_id": key,
            "config_hash": key,
            "gpu_model_norm": "A30",
            "gpu_count": 1,
            "billing_type": "on_demand",
            "price_basis": "per_gpu",
            "raw_price": amount,
            "extra_costs": {
                "included_items": ["disk_cost", "network_cost", "image_cost", "one_off_cost"]
            },
            "access_mode": "PUBLIC",
            "stock_level": "S2",
            "price_level": "P2",
            "availability": "available",
            "fetched_at": at,
            "stock_expires_at": at + 4 * H,
            "price_expires_at": at + 4 * H,
            **updates,
        }
    )


class Source(MockAdapter):
    def __init__(self, *offers: GPUOffer) -> None:
        self.now = NOW
        self.items = offers
        self.fail = False
        super().__init__(lambda: self.now)

    async def fetch_offers(self, query: OfferQuery) -> OfferPage:
        if self.fail:
            raise AdapterError(status_code=502)
        return OfferPage(offers=self.items)


def interval(
    key: str,
    start: datetime,
    end: datetime,
    amount: int | None,
    state: str = "available",
    source: str = SOURCE,
) -> Statement:
    return (
        "INSERT INTO price_intervals VALUES (?,?,?,?,?,?)",
        (source, key, stamp(start), stamp(end), amount, state),
    )


async def saved(db: Writer, key: str = "test") -> list[tuple[str, str, int | None, str]]:
    rows = await db.read(
        "SELECT starts_at,ends_at,price_micro,availability FROM price_intervals "
        "WHERE source=? AND config_hash=? ORDER BY starts_at",
        SOURCE,
        key,
    )
    return [(row[0], row[1], row[2], row[3]) for row in rows]


@pytest.mark.asyncio
async def test_atomic_merge_stale_change_and_rollback(tmp_path: Path) -> None:
    async with Writer(tmp_path / "db") as db:
        for version, hour in enumerate([0, 1, 5], 1):
            assert await db.save_snapshot(SOURCE, version, (quote(NOW + hour * H),))
        assert await saved(db) == [(stamp(NOW), stamp(NOW + 9 * H), 2_000_000, "available")]
        assert not await db.save_snapshot(SOURCE, 2, (quote(NOW + 2 * H, "9"),))
        assert await saved(db) == [(stamp(NOW), stamp(NOW + 9 * H), 2_000_000, "available")]
        with pytest.raises(sqlite3.IntegrityError):
            await db.save_snapshot(
                SOURCE,
                4,
                (quote(NOW + 6 * H, "1"),),
                extra=(
                    ("INSERT INTO snapshots(source,version,health_key) VALUES(?,0,'')", (SOURCE,)),
                ),
            )
        assert (await db.snapshot(SOURCE))[0] == 3
        assert await saved(db) == [(stamp(NOW), stamp(NOW + 9 * H), 2_000_000, "available")]
        assert await db.save_snapshot(SOURCE, 4, (quote(NOW + 6 * H, "1"),))
        assert await saved(db) == [
            (stamp(NOW), stamp(NOW + 6 * H), 2_000_000, "available"),
            (stamp(NOW + 6 * H), stamp(NOW + 10 * H), 1_000_000, "available"),
        ]
        await db.save_snapshot(SOURCE, 5, (quote(NOW + 6 * H, "2"),))
        assert await saved(db) == [(stamp(NOW), stamp(NOW + 10 * H), 2_000_000, "available")]
        await db.save_snapshot(SOURCE, 6, (quote(NOW + 11 * H, "2"),))
        assert len(await saved(db)) == 2


@pytest.mark.asyncio
async def test_split_refresh_duplicates_and_failure_mask(tmp_path: Path) -> None:
    low = quote(amount="1.25", price_expires_at=NOW + H)
    source = Source(quote(), low)
    async with Writer(tmp_path / "db") as db:
        scheduler = Scheduler(db, {MOCK_QUERY: source}, clock=source.clock)
        await scheduler.start()
        try:
            assert (await scheduler.refresh(MOCK_QUERY)).status == "published"
            source.items = (low, quote())
            assert (await scheduler.refresh(MOCK_QUERY)).status == "published"
            assert await saved(db) == [
                (stamp(NOW), stamp(NOW + H), 1_250_000, "available"),
                (stamp(NOW + H), stamp(NOW + 4 * H), None, "available"),
            ]
            source.now += H / 2
            source.items = (quote(source.now, "1.25", price_expires_at=NOW + 2 * H),)
            await scheduler.refresh(MOCK_QUERY)
            assert await saved(db) == [
                (stamp(NOW), stamp(NOW + 2 * H), 1_250_000, "available"),
                (stamp(NOW + 2 * H), stamp(source.now + 4 * H), None, "available"),
            ]
            source.now += H / 2
            source.fail = True
            assert (await scheduler.refresh(MOCK_QUERY)).status == "unknown"
            assert not (await db.snapshot(SOURCE))[1]
            assert await saved(db) == [(stamp(NOW), stamp(NOW + H), 1_250_000, "available")]
            source.now += H
            source.fail = False
            source.items = (quote(source.now, "1.25"),)
            await scheduler.refresh(MOCK_QUERY)
            assert len(await saved(db)) == 2
            source.items = ()
            source.now += H
            await scheduler.refresh(MOCK_QUERY)
            assert (await saved(db))[-1][1] == stamp(source.now)
        finally:
            await scheduler.close()


@pytest.mark.parametrize(
    "updates",
    [
        {"stock_level": "S0"},
        {"stock_level": "S1"},
        {"access_mode": "MANUAL"},
        {"gpu_count": 2, "same_host": False},
        {"gpu_count": 2, "same_host": None},
        {"gpu_count": 2, "same_host": False, "stock_level": "S4"},
        {"availability": "unknown"},
        {"available_count": 1},
        {"stock_expires_at": None},
        {"expires_at": NOW},
    ],
)
def test_untrusted_stock_gives_no_coverage(updates: dict[str, object]) -> None:
    offer = GPUOffer.model_validate(quote().model_dump() | updates)
    assert not quote_intervals(offer)


def test_stock_and_price_evidence_independent() -> None:
    assert not quote_intervals(quote(stock_level="S4").model_copy(update={"available_count": 1}))
    assert not quote_intervals(
        quote().model_copy(update={"stock_level": "S3", "available_count": 2})
    )
    assert quote_intervals(quote(stock_expires_at=None, expires_at=NOW + H))[0].end == NOW + H
    assert (
        quote_intervals(
            quote(availability="unavailable", stock_level="S3", available_count=0, count_unit="gpu")
        )[0].price
        is None
    )
    for offer in (
        quote(amount=None),
        quote(price_expires_at=None),
        quote(price_expires_at=NOW),
        quote(amount="0.0000001"),
        quote(price_basis="package"),
        quote(amount="5000000000000", gpu_count=2, same_host=True),
    ):
        assert quote_intervals(offer)[0].price is None
    with localcontext() as ctx:
        ctx.prec = 3
        assert history_price(quote(amount="1.234567", gpu_count=4, same_host=True)) == Decimal(
            "4.938268"
        )
        assert history_price(quote(amount="0")) == Decimal(0)


@pytest.mark.asyncio
async def test_evidence_isolation_units_and_independent_expiry(tmp_path: Path) -> None:
    at = NOW - 3 * H
    source = Source(
        quote(at, key="p0", price_level="P0"),
        quote(at, key="p1", price_level="P1"),
        quote(at, key="foreign", currency="USD"),
        quote(at, key="unknown", billing_type="unknown"),
        quote(at, key="sold", availability="unavailable"),
        quote(at, key="weak", stock_level="S1"),
        quote(at, key="split", price_expires_at=at + H),
        quote(at, key="gpu", gpu_count=2, stock_level="S4"),
        quote(at, key="machine", gpu_count=2, same_host=True, price_basis="per_machine"),
        quote(
            at,
            key="bundle",
            price_basis="package",
            package_terms={"package_price": "15", "package_duration": 120},
        ),
    )
    app = create_app(Settings(data_dir=tmp_path), adapters={MOCK_QUERY: source}, clock=source.clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
    ):
        runtime: Runtime = app.state.runtime
        db = runtime.db
        assert not await db.read("SELECT 1 FROM price_intervals WHERE config_hash LIKE 'mock-%'")
        assert not await saved(db, "weak")
        response = (await client.get("offers")).json()
        deals = {
            r["config_hash"]: r["deal"]
            for bucket in ("live", "reference", "unranked")
            for r in response[bucket]
        }
        for key in ("p0", "p1", "foreign", "unknown", "sold", "weak", "split"):
            assert deals[key]["current_price"] is None and not deals[key]["is_good_deal"]
            if key != "split":
                assert all(row[2] is None for row in await saved(db, key))
        assert deals["weak"]["query_coverage"] == "0"
        assert deals["sold"]["price_coverage"] is None
        assert deals["split"]["price_coverage"] == "0.3333"
        assert deals["split"]["priced_seconds"] == 3600
        for key, expected in (("gpu", 4), ("machine", 2), ("bundle", 15)):
            assert deals[key]["current_price"] == f"{expected}.000000"
            assert (await saved(db, key))[0][2] == expected * 1_000_000
        assert deals["bundle"]["price_unit"] == "cny_per_package"
        source.items = ()
        await runtime.refresh()
        trend = (await client.get("history", params={**KEY, "config_hash": "bundle"})).json()
        assert trend["price_unit"] == "cny_per_package" and trend["deal"]["current_price"] is None
        assert trend["intervals"][0]["price"] == "15.000000"


@pytest.mark.asyncio
async def test_badge_eligibility_is_separate_from_base_price(tmp_path: Path) -> None:
    source = Source(
        quote(key="live"),
        quote(key="unranked", extra_costs={}),
        quote(key="reference", availability="unavailable"),
    )
    app = create_app(Settings(data_dir=tmp_path), adapters={MOCK_QUERY: source}, clock=source.clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
    ):
        runtime: Runtime = app.state.runtime
        buckets = ("live", "unranked", "reference")
        for key in buckets:
            await runtime.db.transaction(
                interval(key, NOW - 168 * H, NOW - 84 * H, 3_000_000),
                interval(key, NOW - 84 * H, NOW, 2_000_000),
            )
        data = (await client.get("offers")).json()
        for key in buckets:
            (row,) = data[key]
            assert row["config_hash"] == key and row["ranked"] is (key == "live")
            trend = (await client.get("history", params={**KEY, "config_hash": key})).json()
            expected = {
                "price_scope": "base_price",
                "price_unit": "cny_per_hour",
                "weighted_mean": "2.500000",
                "p20": "2.000000",
                "current_price": None if key == "reference" else "2.000000",
                "query_coverage": "1.0000",
                "query_coverage_ok": True,
                "price_coverage_ok": True,
                "priced_duration_ok": True,
                "price_coverage": "1.0000",
                "priced_seconds": 604800,
                "window_hours": 168,
                "reasons": ["missing_current_price"] if key == "reference" else [],
                "is_good_deal": key != "reference",
            }
            assert trend["deal"] == expected
            assert row["deal"] == {**expected, "badge_eligible": key == "live"}


@pytest.mark.asyncio
async def test_gold_standard_api_batch_and_gaps(tmp_path: Path) -> None:
    source = Source(quote(), quote(key="gap"), quote(key="constant"), quote(key="empty"))
    app = create_app(Settings(data_dir=tmp_path), adapters={MOCK_QUERY: source}, clock=source.clock)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
    ):
        runtime: Runtime = app.state.runtime
        db = runtime.db
        rows: list[Statement] = []
        for day in range(7):
            end = NOW - day * DAY
            rows.extend(
                (
                    interval("test", end - DAY, end - H, 2_000_000),
                    interval("test", end - H, end, 1_000_000),
                    interval("gap", end - DAY, end - 14 * H, 2_000_000),
                    interval("gap", end - 12 * H, end, 2_000_000),
                )
            )
        rows.extend(
            (
                interval("constant", NOW - 8 * DAY, NOW, 2_000_000),
                interval("test", NOW - DAY, NOW, 30_000_000, source="b" * 64),
            )
        )
        await db.transaction(*rows)
        with patch.object(db, "market", wraps=db.market) as batch:
            data = (await client.get("offers")).json()
            assert batch.await_count == 1
        deals = {r["config_hash"]: r["deal"] for r in data["live"]}
        base_deal: dict[str, object] = {
            "price_scope": "base_price",
            "is_good_deal": True,
            "weighted_mean": "1.958333",
            "p20": "2.000000",
            "current_price": "2.000000",
            "price_unit": "cny_per_hour",
            "query_coverage": "1.0000",
            "query_coverage_ok": True,
            "price_coverage_ok": True,
            "priced_duration_ok": True,
            "price_coverage": "1.0000",
            "priced_seconds": 604800,
            "window_hours": 168,
            "reasons": [],
        }
        assert deals["test"] == {**base_deal, "badge_eligible": True}
        assert deals["constant"]["reasons"] == ["constant_price"]
        assert deals["gap"]["query_coverage"] == "0.9167"
        empty = deals["empty"]
        assert empty["weighted_mean"] is None and empty["p20"] is None
        assert empty["query_coverage"] == "0" and empty["price_coverage"] is None
        assert empty["priced_seconds"] == 0 and not empty["is_good_deal"]
        trend = (await client.get("history", params=KEY)).json()
        assert trend["deal"] == base_deal and not trend["truncated"]
        day_view = (await client.get("history", params={**KEY, "window_hours": "24"})).json()
        assert day_view["deal"] == {**base_deal, "priced_seconds": 86400, "window_hours": 24}
        assert len(day_view["intervals"]) == 2
        assert (
            day_view["intervals"][0]["end"] == day_view["intervals"][1]["start"] == stamp(NOW - H)
        )
        gap = (
            await client.get("history", params={**KEY, "config_hash": "gap", "window_hours": 24})
        ).json()
        assert (
            gap["deal"]["query_coverage"] == "0.9167" and gap["deal"]["priced_seconds"] == 22 * 3600
        )
        assert gap["intervals"][0]["end"] == stamp(NOW - 14 * H)
        assert gap["intervals"][1]["start"] == stamp(NOW - 12 * H)
        await db.transaction(("UPDATE snapshots SET valid=0", ()))
        assert (await client.get("history", params=KEY)).json()["deal"]["current_price"] is None
        assert all(
            not row["deal"]["is_good_deal"]
            for row in (await client.get("offers")).json()["reference"]
        )


@pytest.mark.asyncio
async def test_mock_seed_once_validation_and_window_clipping(tmp_path: Path) -> None:
    for _ in range(2):
        app = create_app(Settings(data_dir=tmp_path), mock=True, clock=lambda: NOW)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
        ):
            offers = (await client.get("offers")).json()
            b, a = offers["live"]
            assert b["deal"]["is_good_deal"] and b["deal"]["current_price"] == "1.800000"
            assert a["deal"]["reasons"] == ["constant_price"]
            params = {**KEY, "config_hash": "mock-A"}
            chart = (await client.get("history", params=params)).json()
            assert chart["deal"]["price_scope"] == "base_price"
            assert {**chart["deal"], "badge_eligible": True} == a["deal"]
            left, sold, right = chart["intervals"]
            assert left["end"] == stamp(NOW - 48 * H)
            assert sold == {
                "start": stamp(NOW - 46 * H),
                "end": stamp(NOW - 42 * H),
                "availability": "unavailable",
                "price": None,
            }
            assert right["start"] == sold["end"]
            latest = (await client.get("history", params={**params, "window_hours": 1})).json()
            assert latest["intervals"][0]["start"] == latest["window_start"] == stamp(NOW - H)
            assert latest["intervals"][0]["end"] == latest["window_end"] == stamp(NOW)
            assert (
                await client.get("history", params={**params, "window_hours": 720})
            ).status_code == 200
            for arg in (
                {"source": "A" * 64},
                {"source": "xyz"},
                {"config_hash": ""},
                {"config_hash": " "},
                {"config_hash": "x" * 129},
                {"window_hours": 0},
                {"window_hours": 721},
                {"window_hours": "1.5"},
            ):
                assert (await client.get("history", params={**params, **arg})).status_code == 422
            assert (await client.get("history")).status_code == 422
            assert (
                await client.get("history", params={**params, "source": "a" * 64})
            ).status_code == 404
            absent = (await client.get("history", params=KEY)).json()
            assert absent["intervals"] == [] and absent["deal"]["current_price"] is None


@pytest.mark.asyncio
async def test_chart_normalizes_and_caps_only_output(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path), mock=True, clock=lambda: NOW)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client,
    ):
        runtime: Runtime = app.state.runtime
        db = runtime.db
        await db.transaction(
            interval("test", NOW - 30 * H, NOW, 2_000_000),
            interval("test", NOW - 10 * H, NOW - 8 * H, None, "unknown"),
            interval("test", NOW - 8 * H, NOW - 6 * H, None, "unavailable"),
        )
        chart = (await client.get("history", params={**KEY, "window_hours": 24})).json()
        assert chart["deal"]["query_coverage"] == "0.9167"
        assert chart["deal"]["priced_seconds"] == 20 * 3600
        assert [p["availability"] for p in chart["intervals"]] == [
            "available",
            "unavailable",
            "available",
        ]
        points = [
            (
                stamp(NOW - timedelta(minutes=i)),
                stamp(NOW - timedelta(minutes=i - 1)),
                i % 2 * 1_000_000,
            )
            for i in range(1, 2002)
        ]
        await db.transaction(
            (
                "INSERT INTO price_intervals SELECT ?,'dense',value->>0,value->>1,value->>2,"
                "'available' FROM json_each(?)",
                (SOURCE, json.dumps(points)),
            )
        )
        full = (await client.get("history", params={**KEY, "config_hash": "dense"})).json()
        assert full["truncated"] and len(full["intervals"]) == 2000
        assert full["intervals"][0]["start"] == points[1999][0]
        assert full["intervals"][0]["price"] == "0.000000"
        assert full["deal"]["priced_seconds"] == 2001 * 60


@pytest.mark.asyncio
async def test_old_schema_upgrade_and_history_retention(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    legacy = sqlite3.connect(path)
    try:
        legacy.execute(
            "CREATE TABLE price_intervals(source TEXT NOT NULL,config_hash TEXT NOT NULL,"
            "starts_at TEXT NOT NULL,ends_at TEXT NOT NULL,price_micro INTEGER,"
            "availability TEXT NOT NULL,PRIMARY KEY(source,config_hash,starts_at))"
        )
        legacy.execute(*interval("cross", NOW - 40 * DAY, NOW - 29 * DAY, 3_000_000))
        legacy.commit()
    finally:
        legacy.close()
    async with Writer(path) as db:
        await db.transaction(
            interval("gone", NOW - 32 * DAY, NOW - 31 * DAY, 1_000_000),
            interval("inside", NOW - 25 * DAY, NOW - 20 * DAY, 2_000_000),
        )
        await db.prune_history(NOW)
        assert not await saved(db, "gone")
        assert len(await saved(db, "cross")) == len(await saved(db, "inside")) == 1
        assert await db.read("SELECT 1 FROM sqlite_master WHERE name='ix_price_intervals_lookup'")
    async with Writer(path) as db:
        assert len(await saved(db, "cross")) == 1


@pytest.mark.asyncio
async def test_unknown_cuts_tail_and_units_do_not_mix(tmp_path: Path) -> None:
    async with Writer(tmp_path / "db") as db:
        await db.save_snapshot(SOURCE, 1, (quote(price_expires_at=NOW + 2 * H),))
        await db.save_snapshot(SOURCE, 2, (quote(NOW + H, availability="unknown"),))
        assert await saved(db) == [(stamp(NOW), stamp(NOW + H), 2_000_000, "available")]
        await db.save_snapshot(SOURCE, 3, (quote(NOW + 2 * H),))
        await db.save_snapshot(
            SOURCE,
            4,
            (
                quote(
                    NOW + 3 * H,
                    price_basis="package",
                    package_terms={"package_duration": 30, "package_price": "2"},
                ),
            ),
        )
        view = await db.market((SOURCE,), since=NOW - DAY)
        key = (SOURCE, "test")
        assert view.units[key] == "cny_per_package"
        assert len(view.history[key]) == 1 and view.history[key][0].start == NOW + 3 * H


@pytest.mark.asyncio
async def test_same_hash_separate_sources_and_auth_failure(tmp_path: Path) -> None:
    class AuthSource(Source):
        async def fetch_offers(self, query: OfferQuery) -> OfferPage:
            if self.fail:
                raise AdapterError(status_code=403)
            return await super().fetch_offers(query)

    first = replace(MOCK_QUERY, credential_scope="account-a")
    peer = replace(first, endpoint="another")
    other = replace(first, credential_scope="account-b")
    a, b = AuthSource(quote()), Source(quote(amount="9"))
    async with Writer(tmp_path / "db") as db:
        scheduler = Scheduler(db, {first: a, peer: a, other: b}, clock=a.clock)
        await scheduler.start()
        try:
            for query in (first, peer, other):
                assert (await scheduler.refresh(query)).status == "published"
            a.now += H
            a.fail = True
            assert (await scheduler.refresh(first)).status == "unknown"
            view = await db.market(tuple(map(source_id, (first, peer, other))), since=NOW - DAY)
            for query in (first, peer):
                segment = view.history[source_id(query), "test"][0]
                assert segment.price == Decimal(2) and segment.end == a.now
            unaffected = view.history[source_id(other), "test"][0]
            assert unaffected.price == Decimal(9) and unaffected.end == NOW + 4 * H
        finally:
            await scheduler.close()

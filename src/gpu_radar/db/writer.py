"""One connection, owned exclusively by an asyncio task. Jobs contain SQL, never callbacks."""

import asyncio
import json
import os
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar, Self
from uuid import uuid4

import aiosqlite

from gpu_radar.core.history import PriceInterval, price_unit, quote_intervals, representative_offers
from gpu_radar.core.models import GPUOffer, Intent, ProviderHealth
from gpu_radar.core.money import micro as micro
from gpu_radar.core.money import yuan as yuan

type Statement = tuple[str, tuple[object, ...]]
type Rows = list[sqlite3.Row]
type Results = list[Rows]

PRAGMAS = {
    "journal_mode": ("WAL", "wal"),
    "synchronous": ("FULL", 2),
    "foreign_keys": ("ON", 1),
    "busy_timeout": ("5000", 5000),
}
_MONEY = {
    "raw_price",
    "minimum_charge",
    "price_cny_per_gpu_hour",
    "total_cny_per_hour",
    "effective_task_cost",
    "cost_upper_bound",
    "disk_cost",
    "network_cost",
    "image_cost",
    "one_off_cost",
    "package_price",
    "overage_cny_per_hour",
    "price_cap",
}


def stamp(at: datetime) -> str:
    if at.utcoffset() is None:
        raise ValueError("Timezone required")
    return at.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(slots=True)
class MarketWindow:
    offers: list[tuple[str, int, bool, GPUOffer]]
    history: dict[tuple[str, str], list[PriceInterval]]
    units: dict[tuple[str, str], str]


def invalidate_history(health_key: str, now: datetime) -> tuple[Statement, ...]:
    """Mirror the exact snapshot scope, including any sibling invalidated by auth failure."""
    boundary = stamp(now)
    return (
        (
            "DELETE FROM price_intervals WHERE source IN "
            "(SELECT source FROM snapshots LEFT JOIN source_observations USING(source) "
            "WHERE health_key=? AND COALESCE(observed_at,'')<=?) AND starts_at>=?",
            (health_key, boundary, boundary),
        ),
        (
            "UPDATE price_intervals SET ends_at=? WHERE source IN "
            "(SELECT source FROM snapshots LEFT JOIN source_observations USING(source) "
            "WHERE health_key=? AND COALESCE(observed_at,'')<=?) AND ends_at>?",
            (boundary, health_key, boundary, boundary),
        ),
        (
            "UPDATE source_observations SET observed_at=? WHERE observed_at<? "
            "AND source IN (SELECT source FROM snapshots WHERE health_key=?)",
            (boundary, boundary, health_key),
        ),
    )


def _write_segment(source: str, config: str, part: PriceInterval) -> tuple[Statement, ...]:
    """Replace the superseded tail and extend a touching run, entirely inside the writer job."""
    start, end = stamp(part.start), stamp(part.end)
    state, units = part.availability.value, micro(part.price)
    # A prior split may have scheduled an unpriced tail which has not even begun yet.
    return (
        (
            "DELETE FROM price_intervals WHERE source=? AND config_hash=? AND starts_at>=? "
            "AND (starts_at>? OR availability!=? OR price_micro IS NOT ?)",
            (source, config, start, start, state, units),
        ),
        (
            "UPDATE price_intervals SET ends_at=? WHERE source=? AND config_hash=? "
            "AND starts_at<? AND ends_at>? AND (availability!=? OR price_micro IS NOT ?)",
            (start, source, config, start, start, state, units),
        ),
        (
            """INSERT INTO price_intervals
            (source,config_hash,starts_at,ends_at,price_micro,availability)
            VALUES (?1,?2,COALESCE((
                SELECT starts_at FROM price_intervals
                WHERE source=?1 AND config_hash=?2 AND starts_at<=?3 AND ends_at>=?3
                  AND availability=?6 AND price_micro IS ?5
                  AND starts_at>=COALESCE((SELECT unit_since FROM price_series
                        WHERE source=?1 AND config_hash=?2),'')
                ORDER BY starts_at DESC LIMIT 1
            ),?3),?4,?5,?6)
            ON CONFLICT(source,config_hash,starts_at) DO UPDATE SET
              ends_at=CASE WHEN availability=excluded.availability
                               AND price_micro IS excluded.price_micro
                           THEN MAX(ends_at,excluded.ends_at) ELSE excluded.ends_at END,
              price_micro=excluded.price_micro,availability=excluded.availability""",
            (source, config, start, end, units, state),
        ),
    )


def _history_sql(
    source: str,
    offers: tuple[GPUOffer, ...],
    observed_at: datetime | None,
    *,
    complete: bool = True,
) -> list[Statement]:
    actions: list[Statement] = []
    if complete and observed_at is not None:
        # An absent configuration is no longer confirmed by the new complete snapshot.
        at = stamp(observed_at)
        actions.extend(
            (
                (
                    "DELETE FROM price_intervals WHERE source=? AND starts_at>=? AND config_hash "
                    "NOT IN (SELECT json_extract(payload,'$.config_hash') "
                    "FROM offers WHERE source=?)",
                    (source, at, source),
                ),
                (
                    "UPDATE price_intervals SET ends_at=? WHERE source=? AND ends_at>? "
                    "AND config_hash NOT IN (SELECT json_extract(payload,'$.config_hash') "
                    "FROM offers WHERE source=?)",
                    (at, source, at, source),
                ),
            )
        )
    for offer in offers:
        config = offer.config_hash
        start = stamp(offer.fetched_at)
        parts = quote_intervals(offer)
        if not parts:
            actions.extend(
                (
                    (
                        "DELETE FROM price_intervals WHERE source=? AND config_hash=? "
                        "AND starts_at>=?",
                        (source, config, start),
                    ),
                    (
                        "UPDATE price_intervals SET ends_at=? WHERE source=? AND config_hash=? "
                        "AND ends_at>?",
                        (start, source, config, start),
                    ),
                )
            )
            continue
        # Equal numeric prices in different units are still distinct runs.
        actions.append(
            (
                "DELETE FROM price_intervals WHERE source=? AND config_hash=? "
                "AND starts_at=? AND EXISTS (SELECT 1 FROM price_series "
                "WHERE source=? AND config_hash=? AND price_unit!=?)",
                (source, config, start, source, config, price_unit(offer)),
            )
        )
        actions.append(
            (
                "UPDATE price_intervals SET ends_at=? WHERE source=? AND config_hash=? "
                "AND starts_at<? AND ends_at>? AND EXISTS (SELECT 1 FROM price_series "
                "WHERE source=? AND config_hash=? AND price_unit!=?)",
                (start, source, config, start, start, source, config, price_unit(offer)),
            )
        )
        actions.append(
            (
                "INSERT INTO price_series(source,config_hash,price_unit) VALUES(?,?,?) "
                "ON CONFLICT(source,config_hash) DO UPDATE SET "
                "price_unit=excluded.price_unit,unit_since=? WHERE price_unit!=excluded.price_unit",
                (source, config, price_unit(offer), start),
            )
        )
        for part in parts:
            actions.extend(_write_segment(source, config, part))
    return actions


def _convert(fields: dict[str, Any], *, encode: bool) -> dict[str, Any]:
    for key, value in fields.items():
        if key in _MONEY and value is not None:
            fields[key] = micro(Decimal(value)) if encode else yuan(value)
    return fields


def pack(offer: GPUOffer) -> str:
    fields = offer.model_dump(mode="json")
    for key in ("extra_costs", "package_terms", "quote_lock"):
        if fields[key] is not None:
            _convert(fields[key], encode=True)
    return json.dumps(_convert(fields, encode=True), ensure_ascii=False)


def unpack(payload: str) -> GPUOffer:
    return GPUOffer.model_validate(json.loads(payload, object_hook=_from_json))


def _from_json(fields: dict[str, Any]) -> dict[str, Any]:
    return _convert(fields, encode=False)


def event(
    kind: str, data: dict[str, object], at: datetime, event_id: str | None = None
) -> Statement:
    return (
        "INSERT INTO events(event_id,kind,payload,created_at) VALUES(?,?,?,?)",
        (event_id or uuid4().hex, kind, json.dumps(data, ensure_ascii=False), stamp(at)),
    )


@dataclass(slots=True)
class _Job:
    statements: tuple[Statement, ...]
    result: asyncio.Future[Results]
    write: bool
    guarded: bool


def _acquire_file_lock(lock_path: Path) -> int:
    """Acquire a non-blocking cross-process exclusive lock on lock_path."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise RuntimeError("Database is already locked by another process") from None
    return fd


def _release_file_lock(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(fd)


class Writer:
    _active: ClassVar[set[Path]] = set()

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        self._lock_fd: int | None = None
        self._queue = asyncio.Queue[_Job | None]()
        self._task: asyncio.Task[None] | None = None
        self.pragmas: dict[str, str | int] = {}

    async def __aenter__(self) -> Self:
        if self.path in self._active:
            raise RuntimeError("Database already has a writer")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_fd = _acquire_file_lock(self._lock_path)
        self._active.add(self.path)
        ready = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._run(ready))
        try:
            await ready
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        task, self._task = self._task, None
        try:
            if task is not None:
                self._queue.put_nowait(None)
                await task
        finally:
            self._active.discard(self.path)
            fd, self._lock_fd = self._lock_fd, None
            if fd is not None:
                _release_file_lock(fd)

    async def _initialize(self, db: aiosqlite.Connection) -> None:
        db.row_factory = sqlite3.Row
        # Match Python's Unicode model filter. SQLite NOCASE only folds ASCII.
        # aiosqlite leaves the callback's return type unspecified.
        await db.create_function(  # pyright: ignore[reportUnknownMemberType]
            "radar_casefold", 1, str.casefold, deterministic=True
        )
        for name, (setting, expected) in PRAGMAS.items():
            await db.execute_fetchall(f"PRAGMA {name} = {setting}")
            rows = list(await db.execute_fetchall(f"PRAGMA {name}"))
            if not rows or rows[0][0] != expected:
                raise RuntimeError(f"SQLite PRAGMA verification failed: {name}")
            self.pragmas[name] = rows[0][0]
        script = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        columns = await db.execute_fetchall("PRAGMA table_info(relay_sessions)")
        if columns and not any(row[1] == "probe_pending" for row in columns):
            # Extend the old CHECK atomically using the schema for fresh installs.
            # The old revoke failure path kept its retry row as 'unconfigured'.
            before = "ALTER TABLE relay_sessions RENAME TO legacy_relay_sessions;"
            after = """
                INSERT INTO relay_sessions(provider,account_alias,source_origin,cookie_count,
                    header_names,status,synced_at,last_error_reason,last_error_at)
                SELECT provider,account_alias,source_origin,cookie_count,header_names,
                    CASE WHEN status='unconfigured' THEN 'revoke_pending' ELSE status END,
                    synced_at,last_error_reason,last_error_at FROM legacy_relay_sessions;
                DROP TABLE legacy_relay_sessions;
            """
            script = "\n".join((before, script, after))
        await db.executescript("BEGIN IMMEDIATE;\n" + script + "\nCOMMIT;")
        columns = await db.execute_fetchall("PRAGMA table_info(notifications)")
        if not any(row[1] == "accepted_at" for row in columns):
            await db.execute_fetchall("ALTER TABLE notifications ADD COLUMN accepted_at TEXT")
        # Legacy snapshots have no observation watermark. Infer it from actual
        # samples, never from a projected TTL or a future unpriced interval.
        legacy = await db.execute_fetchall(
            "SELECT s.source,json_extract(o.payload,'$.fetched_at'),"
            "json_extract(h.payload,'$.last_success_at') FROM snapshots s "
            "LEFT JOIN offers o USING(source) LEFT JOIN provider_health h USING(health_key) "
            "LEFT JOIN source_observations t USING(source) WHERE t.observed_at IS NULL"
        )
        latest: dict[str, datetime] = {}
        for source, fetched, success in legacy:
            for value in (fetched, success):
                if value:
                    at = datetime.fromisoformat(value)
                    latest[source] = max(at, latest.get(source, at))
        if latest:
            await db.executemany(
                "INSERT OR IGNORE INTO source_observations VALUES(?,?)",
                [(source, stamp(at)) for source, at in latest.items()],
            )

    async def _run(self, ready: asyncio.Future[None]) -> None:
        try:
            async with aiosqlite.connect(self.path, isolation_level=None) as db:
                await self._initialize(db)
                if not ready.done():
                    ready.set_result(None)
                while (job := await self._queue.get()) is not None:
                    try:
                        results = await self._execute(db, job)
                    except Exception as exc:
                        if not job.result.done():
                            job.result.set_exception(exc.with_traceback(None))
                    else:
                        if not job.result.done():
                            job.result.set_result(results)
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                raise

    @staticmethod
    async def _execute(db: aiosqlite.Connection, job: _Job) -> Results:
        results: Results = []
        if job.write:
            await db.execute_fetchall("BEGIN IMMEDIATE")
        try:
            for sql, args in job.statements:
                rows = list(await db.execute_fetchall(sql, args))
                results.append(rows)
                if job.guarded and len(results) == 1 and not rows:
                    break
            if job.write:
                await db.commit()
            return results
        except BaseException:
            if job.write:
                await db.rollback()
            raise

    async def _submit(
        self, statements: tuple[Statement, ...], *, write: bool, guarded: bool
    ) -> Results:
        if self._task is None or self._task.done():
            raise RuntimeError("Writer is closed")
        result: asyncio.Future[Results] = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(_Job(statements, result, write, guarded))
        return await result

    async def transaction(self, *statements: Statement, guarded: bool = False) -> Results:
        """With guarded=True the remaining batch only runs if statement 1 returned rows."""
        return await self._submit(statements, write=True, guarded=guarded)

    async def read(self, sql: str, *args: object) -> Rows:
        if not sql.lstrip().upper().startswith("SELECT "):
            raise ValueError("Expected SELECT")
        return (await self._submit(((sql, args),), write=False, guarded=False))[0]

    async def save_snapshot(
        self,
        source: str,
        version: int,
        offers: tuple[GPUOffer, ...],
        *,
        health_key: str = "",
        extra: tuple[Statement, ...] = (),
        observed_at: datetime | None = None,
        complete: bool = True,
    ) -> bool:
        offers = tuple(representative_offers(offers).values())
        observation = observed_at or max((o.fetched_at for o in offers), default=None)
        watermark = stamp(observation) if observation is not None else None
        earliest = min((stamp(o.fetched_at) for o in offers), default=watermark)
        if observation and any(o.fetched_at > observation for o in offers):
            return False
        if complete:
            merge: tuple[Statement, ...] = (
                ("DELETE FROM offers WHERE source=?", (source,)),
                *(
                    (
                        "INSERT INTO offers(source,position,payload) VALUES(?,?,?)",
                        (source, i, pack(o)),
                    )
                    for i, o in enumerate(offers)
                ),
            )
        else:
            # Retain only still-valid, unobserved rows with their original timestamps.
            # The upsert below preserves the old validity bit until this merge completes.
            merge = (
                (
                    "DELETE FROM offers WHERE source=? AND ("
                    "NOT (SELECT valid FROM snapshots WHERE source=offers.source) OR "
                    "json_extract(payload,'$.config_hash') IN (SELECT value FROM json_each(?)) OR "
                    "julianday(json_extract(payload,'$.stock_expires_at'))<=julianday(?))",
                    (source, json.dumps([o.config_hash for o in offers]), watermark),
                ),
                *(
                    (
                        "INSERT INTO offers(source,position,payload) "
                        "SELECT ?,COALESCE(MAX(position),-1)+1,? FROM offers WHERE source=?",
                        (source, pack(o), source),
                    )
                    for o in offers
                ),
            )
        results = await self.transaction(
            (
                "INSERT INTO snapshots(source,version,health_key) SELECT ?,?,? "
                "WHERE NOT EXISTS (SELECT 1 FROM source_observations "
                "WHERE source=? AND observed_at>?) "
                "ON CONFLICT(source) DO UPDATE SET version=excluded.version,"
                "health_key=excluded.health_key WHERE excluded.version>snapshots.version "
                "RETURNING version",
                (source, version, health_key, source, earliest),
            ),
            (
                "INSERT INTO source_observations SELECT ?,? WHERE ? IS NOT NULL "
                "ON CONFLICT(source) DO UPDATE SET observed_at=excluded.observed_at",
                (source, watermark, watermark),
            ),
            *merge,
            ("UPDATE snapshots SET valid=1 WHERE source=?", (source,)),
            *_history_sql(source, offers, observed_at, complete=complete),
            *extra,
            guarded=True,
        )
        return bool(results[0])

    async def snapshot(self, source: str) -> tuple[int, bool, tuple[GPUOffer, ...]]:
        rows = await self.read(
            "SELECT version,valid,payload FROM snapshots LEFT JOIN offers "
            "USING(source) WHERE source=? ORDER BY position",
            source,
        )
        if not rows:
            return 0, False, ()
        return rows[0][0], bool(rows[0][1]), tuple(unpack(r[2]) for r in rows if r[2] is not None)

    async def market(
        self,
        sources: tuple[str, ...],
        *,
        since: datetime | None = None,
        config_hash: str | None = None,
        gpu_model: str | None = None,
        gpu_count: int | None = None,
    ) -> MarketWindow:
        """Read snapshots and matching series in a single non-interleaved queue job.

        Model and count narrow history only, preserving all legacy duplicates for
        representative selection before the board filters its listings.
        """
        encoded = json.dumps(sources)
        statements: list[Statement] = [
            (
                "SELECT source,version,valid,payload FROM snapshots JOIN offers USING(source) "
                "JOIN json_each(?) AS selected ON selected.value=source "
                "WHERE (? IS NULL OR json_extract(payload,'$.config_hash')=?) "
                "ORDER BY selected.key,position",
                (encoded, config_hash, config_hash),
            )
        ]
        if since is not None:
            statements.append(
                (
                    """WITH wanted(source,config_hash) AS (
                    SELECT source,json_extract(payload,'$.config_hash') FROM offers
                     WHERE ?2 IS NULL AND source IN (SELECT value FROM json_each(?1))
                       AND (?4 IS NULL OR
                            radar_casefold(json_extract(payload,'$.gpu_model_norm'))=?4)
                       AND (?5 IS NULL OR json_extract(payload,'$.gpu_count')=?5)
                    UNION SELECT value,?2 FROM json_each(?1) WHERE ?2 IS NOT NULL
                )
                SELECT w.source,w.config_hash,s.price_unit,p.starts_at,p.ends_at,
                       p.availability,p.price_micro
                FROM wanted w LEFT JOIN price_series s USING(source,config_hash)
                LEFT JOIN price_intervals p
                  ON p.source=w.source AND p.config_hash=w.config_hash
                  AND p.ends_at>?3 AND p.starts_at>=COALESCE(s.unit_since,'')""",
                    (
                        encoded,
                        config_hash,
                        stamp(since),
                        gpu_model.casefold() if gpu_model else None,
                        gpu_count,
                    ),
                )
            )
        results = await self._submit(tuple(statements), write=False, guarded=False)
        # Existing databases may still contain duplicate positions from older snapshots.
        by_source: dict[str, list[GPUOffer]] = {}
        snapshots: dict[str, tuple[int, bool]] = {}
        for source, version, valid, payload in results[0]:
            by_source.setdefault(source, []).append(unpack(payload))
            snapshots[source] = version, bool(valid)
        market = MarketWindow(
            [
                (source, *snapshots[source], offer)
                for source, group in by_source.items()
                for offer in representative_offers(group).values()
            ],
            {},
            {},
        )
        if since is not None:
            for source, config, unit, start, end, state, amount in results[1]:
                key = (source, config)
                if unit:
                    market.units[key] = unit
                if start is not None:
                    market.history.setdefault(key, []).append(
                        PriceInterval(
                            datetime.fromisoformat(start),
                            datetime.fromisoformat(end),
                            state,
                            yuan(amount),
                        )
                    )
        return market

    async def intents(self) -> list[Intent]:
        return [
            Intent(
                intent_id=r[0],
                gpu_model_norm=r[1],
                min_vram_gb=r[2],
                gpu_count=r[3],
                runtime_minutes=r[4],
                budget_cny=yuan(r[5]),
                enabled=bool(r[6]),
            )
            for r in await self.read("SELECT * FROM intents ORDER BY intent_id")
        ]

    async def revision(self, intent_id: str) -> int:
        rows = await self.read("SELECT revision FROM intent_revisions WHERE intent_id=?", intent_id)
        return rows[0][0] if rows else 0

    async def save_intent(
        self, item: Intent, *, update: bool = False, effects: tuple[Statement, ...] = ()
    ) -> bool:
        values = (
            item.gpu_model_norm,
            item.min_vram_gb,
            item.gpu_count,
            item.runtime_minutes,
            micro(item.budget_cny),
            item.enabled,
            item.intent_id,
        )
        sql = (
            "UPDATE intents SET gpu_model_norm=?,min_vram_gb=?,gpu_count=?,runtime_minutes=?,"
            "budget_micro=?,enabled=? WHERE intent_id=? RETURNING intent_id"
            if update
            else "INSERT INTO intents(gpu_model_norm,min_vram_gb,gpu_count,runtime_minutes,"
            "budget_micro,enabled,intent_id) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(intent_id) DO NOTHING RETURNING intent_id"
        )
        revision: Statement = (
            "INSERT INTO intent_revisions VALUES(?,1) ON CONFLICT(intent_id) "
            "DO UPDATE SET revision=revision+1",
            (item.intent_id,),
        )
        return bool((await self.transaction((sql, values), revision, *effects, guarded=True))[0])

    async def delete_intent(self, intent_id: str) -> bool:
        return bool(
            (
                await self.transaction(
                    ("DELETE FROM intents WHERE intent_id=? RETURNING intent_id", (intent_id,))
                )
            )[0]
        )

    async def health(
        self, key: str
    ) -> tuple[ProviderHealth, datetime | None, datetime | None] | None:
        rows = await self.read(
            "SELECT payload,expires_at,retry_at FROM provider_health WHERE health_key=?", key
        )
        if not rows:
            return None
        payload, expiry, retry = rows[0]
        return (
            ProviderHealth.model_validate_json(payload),
            datetime.fromisoformat(expiry) if expiry else None,
            datetime.fromisoformat(retry) if retry else None,
        )

    async def relay_sessions(self) -> Rows:
        return await self.read("SELECT * FROM relay_sessions ORDER BY provider,account_alias")

    async def save_relay_session(
        self,
        provider: str,
        account_alias: str,
        source_origin: str,
        cookie_count: int,
        header_names: tuple[str, ...],
        synced_at: datetime,
        *,
        probe_pending: bool = False,
    ) -> None:
        # A new token alone doesn't close a circuit. Only publishing a good probe does.
        await self.transaction(
            (
                """INSERT INTO relay_sessions
               (provider,account_alias,source_origin,cookie_count,header_names,status,synced_at,probe_pending)
               VALUES(?,?,?,?,?,'synced_standby',?,?)
               ON CONFLICT(provider,account_alias) DO UPDATE SET
               source_origin=excluded.source_origin,cookie_count=excluded.cookie_count,
               header_names=excluded.header_names,synced_at=excluded.synced_at,
               probe_pending=excluded.probe_pending,
               status=CASE WHEN status='circuit_open' THEN status ELSE excluded.status END""",
                (
                    provider,
                    account_alias,
                    source_origin,
                    cookie_count,
                    json.dumps(sorted(header_names)),
                    stamp(synced_at),
                    probe_pending,
                ),
            )
        )

    async def delete_relay_session(
        self, provider: str, account_alias: str, *, extra: tuple[Statement, ...] = ()
    ) -> None:
        await self.transaction(
            (
                "DELETE FROM relay_sessions WHERE provider=? AND account_alias=?",
                (provider, account_alias),
            ),
            *extra,
        )

    async def mark_relay_circuit_open(
        self,
        provider: str,
        account_alias: str,
        reason: str,
        now: datetime,
        *,
        extra: tuple[Statement, ...] = (),
    ) -> None:
        if reason not in {"auth", "captcha", "rate_limit"}:
            raise ValueError("Invalid relay failure")
        await self.transaction(
            (
                "UPDATE relay_sessions SET status='circuit_open',probe_pending=0,"
                "last_error_reason=?,last_error_at=? "
                "WHERE provider=? AND account_alias=?",
                (reason, stamp(now), provider, account_alias),
            ),
            *extra,
        )

    async def deliveries(self, event_id: str, recipient_id: str) -> dict[str, str]:
        rows = await self.read(
            "SELECT channel,status FROM notifications WHERE event_id=? AND recipient_id=?",
            event_id,
            recipient_id,
        )
        return {row[0]: row[1] for row in rows}

    async def notification_stats(self) -> dict[str, sqlite3.Row]:
        rows = await self.read(
            """SELECT group_name, MAX(accepted_at) FILTER (WHERE status='sent') AS accepted,
                      SUM(status IN ('pending','waiting','sending')) AS pending,
                      SUM(status='unknown') AS uncertain,
                      SUM(status IN ('failed','error')) AS errors,
                      MAX(status='error') AS bad_record
               FROM notifications GROUP BY group_name"""
        )
        return {row["group_name"]: row for row in rows}

    async def pruned_seq(self) -> int:
        rows = await self.read("SELECT value FROM retention_state WHERE key='pruned_seq'")
        return int(rows[0][0]) if rows else 0

    async def event_batch(self, after: int) -> tuple[int, Rows]:
        """Keep the watermark and its page together even for a slow subscriber."""
        state, rows = await self._submit(
            (
                ("SELECT value FROM retention_state WHERE key='pruned_seq'", ()),
                (
                    "SELECT seq,kind,payload FROM events WHERE seq > CASE WHEN ?1>0 "
                    "THEN MAX(?1,COALESCE((SELECT value FROM retention_state "
                    "WHERE key='pruned_seq'),0)) ELSE ?1 END ORDER BY seq LIMIT 100",
                    (after,),
                ),
            ),
            write=False,
            guarded=False,
        )
        return (int(state[0][0]) if state else 0), rows

    async def prune_history(
        self, now: datetime, *, retention_days: int = 7, max_events: int = 20_000
    ) -> int:
        """Keep at least the full 720-hour trend window, independently of event pruning."""
        if retention_days < 1 or max_events < 1:
            raise ValueError("Invalid retention limits")
        cutoff = stamp(now - timedelta(days=retention_days))
        cutoff_day = (
            (now.astimezone(timezone(timedelta(hours=8))) - timedelta(days=retention_days))
            .date()
            .isoformat()
        )
        res = await self.transaction(
            (
                "DELETE FROM events WHERE created_at<? "
                "AND event_id NOT IN (SELECT event_id FROM matches) "
                "AND event_id NOT IN (SELECT event_id FROM active_hit_receipts) "
                "AND event_id NOT IN ("
                "SELECT event_id FROM notifications "
                "WHERE status IN ('pending','waiting','sending','unknown')"
                ") RETURNING seq",
                (cutoff,),
            ),
            (
                "DELETE FROM events WHERE seq IN ("
                "SELECT seq FROM events "
                "WHERE event_id NOT IN (SELECT event_id FROM matches) "
                "AND event_id NOT IN (SELECT event_id FROM active_hit_receipts) "
                "AND event_id NOT IN ("
                "SELECT event_id FROM notifications "
                "WHERE status IN ('pending','waiting','sending','unknown')"
                ") ORDER BY seq DESC LIMIT -1 OFFSET ?"
                ") RETURNING seq",
                (max_events,),
            ),
            (
                "DELETE FROM notifications WHERE due<? "
                "AND status IN ('sent','void','skipped','failed','error') "
                "AND event_id NOT IN (SELECT event_id FROM matches) "
                "AND event_id NOT IN (SELECT event_id FROM active_hit_receipts)",
                (cutoff,),
            ),
            ("DELETE FROM channel_limits WHERE day<?", (cutoff_day,)),
            (
                "DELETE FROM price_intervals WHERE ends_at<?",
                (stamp(now - timedelta(days=max(retention_days, 30))),),
            ),
            (
                "DELETE FROM price_series WHERE NOT EXISTS (SELECT 1 FROM price_intervals p "
                "WHERE p.source=price_series.source AND p.config_hash=price_series.config_hash)",
                (),
            ),
        )
        return len(res[0]) + len(res[1])

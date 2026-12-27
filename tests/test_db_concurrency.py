import asyncio
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from gpu_radar.config import Settings
from gpu_radar.core.models import Intent
from gpu_radar.db.writer import PRAGMAS, Writer, micro


def test_openid_config(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_path: Path) -> bool:
        return False

    monkeypatch.setattr(Path, "is_file", missing)
    monkeypatch.setattr(Path, "exists", missing)
    config = Settings.from_env(environ={"WECHAT_OPENID": "example-openid", "WECHAT_OPEN_ID": "old"})
    assert set(config.credentials) == {"WECHAT_OPENID"}
    assert config.credentials["WECHAT_OPENID"].get_secret_value() == "example-openid"
    assert "example-openid" not in repr(config) + config.model_dump_json()


@pytest.mark.asyncio
async def test_startup_modes_and_exclusivity(tmp_path: Path) -> None:
    path = tmp_path / "radar.db"
    async with Writer(path) as db:
        assert db.pragmas == {
            "journal_mode": "wal",
            "synchronous": 2,
            "foreign_keys": 1,
            "busy_timeout": 5000,
        }
        with pytest.raises(RuntimeError, match="already"):
            async with Writer(path):
                pytest.fail("Two writers admitted")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(PRAGMAS))
async def test_pragma_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setitem(PRAGMAS, name, (PRAGMAS[name][0], "unexpected"))
    with pytest.raises(RuntimeError, match=name):
        async with Writer(tmp_path / "db"):
            pytest.fail("Unverified connection")


@pytest.mark.asyncio
async def test_unique_constraints_and_money(tmp_path: Path) -> None:
    async with Writer(tmp_path / "db") as db:
        intent = Intent(
            intent_id="i",
            gpu_model_norm="A16",
            gpu_count=1,
            runtime_minutes=10,
            budget_cny=Decimal("0.123456"),
        )
        assert await db.save_intent(intent)
        assert (await db.read("SELECT budget_micro FROM intents"))[0][0] == 123456
        assert await db.intents() == [intent]
        assert micro(None) is None
        with pytest.raises(ValueError):
            micro(Decimal("0.0000001"))
        await db.transaction(
            ("INSERT INTO orders VALUES('1','i',1,'active')", ()),
            ("INSERT INTO orders VALUES('2','i',0,'done')", ()),
        )
        with pytest.raises(sqlite3.IntegrityError):
            await db.transaction(("INSERT INTO orders VALUES('3','i',1,'active')", ()))
        for sql in (
            "INSERT INTO budget_ledger VALUES('e',NULL,1,'pending')",
            "INSERT INTO notifications(event_id,recipient_id,channel,group_name,priority,"
            "message,status,attempts,due) VALUES('e','r','c','wechat','P1','{}','pending',0,'now')",
        ):
            await db.transaction((sql, ()))
            with pytest.raises(sqlite3.IntegrityError):
                await db.transaction((sql, ()))


@pytest.mark.asyncio
async def test_isolated_batch_rollback_and_serialization(tmp_path: Path) -> None:
    async with Writer(tmp_path / "db") as db:

        async def submit(name: str, fail: bool) -> None:
            await db.transaction(
                ("INSERT INTO providers VALUES(?,?)", (name, "start")),
                ("INSERT INTO providers VALUES(?,?)", (name if fail else name + "-2", "end")),
            )

        async with asyncio.timeout(5):
            results = await asyncio.gather(
                submit("bad", True), submit("good", False), return_exceptions=True
            )
            assert isinstance(results[0], sqlite3.IntegrityError)
            assert results[1] is None
            await asyncio.gather(*(submit(str(i), False) for i in range(15)))
        rows = await db.read("SELECT display_name FROM providers ORDER BY rowid")
        assert [r[0] for r in rows] == ["start", "end"] * 16
        assert not await db.read("SELECT provider FROM providers WHERE provider='bad'")

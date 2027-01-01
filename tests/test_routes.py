"""Local HTTP caching and explicit versus automatic source recovery."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from gpu_radar.adapters.base import AdapterError
from gpu_radar.config import Settings
from gpu_radar.core.scheduler import source_id
from gpu_radar.main import MOCK_QUERY, MockAdapter, Runtime, create_app


@pytest.mark.asyncio
async def test_revalidate_entry_page_never_cache_pairing_token(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path), mock=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        ) as client,
    ):
        page = await client.get("/")
        assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
        assert page.headers["content-type"].startswith("text/html")
        for rotate in (False, True):
            token = await client.post("/api/v1/auth/pairing-token", json={"rotate": rotate})
            assert token.status_code == 200 and token.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("delay", [None, 600, 31 * 86400, 10**100])
async def test_refresh_respects_persisted_pause_and_explicit_probe(
    tmp_path: Path, legacy: bool, delay: int | None
) -> None:
    now = datetime(2027, 1, 1, tzinfo=UTC)
    adapter = MockAdapter(lambda: now)
    app = create_app(
        Settings(data_dir=tmp_path), adapters={MOCK_QUERY: adapter}, clock=adapter.clock
    )
    error = AdapterError(status_code=200 if delay is None else 429, retry_after_seconds=delay)
    with patch.object(adapter, "fetch_offers", side_effect=error):
        async with app.router.lifespan_context(app):
            runtime: Runtime = app.state.runtime
            if delay == 600:
                for _ in range(2):
                    now += timedelta(seconds=600)
                    await runtime.refresh()
            if legacy:
                await runtime.db.transaction(
                    (
                        "UPDATE provider_health SET payload=json_remove(payload,"
                        "'$.last_failure','$.manual_only','$.server_retry_at')",
                        (),
                    )
                )
    now += timedelta(seconds=599) if delay == 600 else timedelta(days=32)
    with patch.object(adapter, "fetch_offers", wraps=adapter.fetch_offers) as read:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765/api/v1/"
            ) as client,
        ):
            assert (await client.post("refresh")).json()["results"][0]["status"] == "paused"
            read.assert_not_awaited()
            if delay == 600:
                now += timedelta(seconds=1)
                assert (await client.post("refresh")).json()["results"][0]["status"] == "published"
            else:
                result = await client.post("health/probe", json={"source": source_id(MOCK_QUERY)})
                if delay == 10**100:
                    assert result.json()["status"] == "backoff"
                    read.assert_not_awaited()
                    return
                assert result.json()["status"] == "published"
            read.assert_awaited_once()

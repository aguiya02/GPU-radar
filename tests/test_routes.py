"""Local HTTP caching contracts for the dashboard and pairing response."""

from pathlib import Path

import httpx
import pytest

from gpu_radar.config import Settings
from gpu_radar.main import create_app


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

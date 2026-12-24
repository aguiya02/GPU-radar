from pathlib import Path

import httpx
import pytest

from gpu_radar.config import Settings
from gpu_radar.main import create_app

STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "gpu_radar" / "web" / "static"


def test_static_assets_are_offline_and_xss_safe() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    assert "/static/styles.css" in html
    assert "/static/app.js" in html
    for content in (html, css, js):
        assert "http://" not in content
        assert "https://" not in content
    assert "innerHTML" not in js


@pytest.mark.asyncio
async def test_app_serves_dashboard_and_static_assets(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path), mock=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        ) as client,
    ):
        index_resp = await client.get("/")
        assert index_resp.status_code == 200
        assert "text/html" in index_resp.headers["content-type"]
        assert "GPU Radar" in index_resp.text

        css_resp = await client.get("/static/styles.css")
        assert css_resp.status_code == 200
        assert "text/css" in css_resp.headers["content-type"]

        js_resp = await client.get("/static/app.js")
        assert js_resp.status_code == 200
        assert "javascript" in js_resp.headers["content-type"]


def test_dashboard_freshness_and_replay_contract() -> None:
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "generation !== state.generation.offers" in js
    assert (
        "offer.stock_expires_at, offer.price_expires_at" in js
        and "limits.push(offer.expires_at)" in js
    )
    assert "state.expiryTimer = window.setTimeout" in js
    assert "if (!data.replay) showToast" in js and "历史命中回放" in js
    assert "scheduleReload()" in js.split("source.onopen =")[1].split("source.onerror")[0]


def test_decimal_units_and_strict_integer_controls() -> None:
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "parseInt(" not in js and "Number.isSafeInteger" in js
    assert "terms?.package_price, offer.currency" in js
    assert "formatYuan(offer.raw_price, offer.currency)" in js
    assert "fraction.search" in js and "trimmed.slice(0, 4)" not in js
    assert html.count('pattern="[0-9]+"') == 5


def test_deal_badges_and_native_svg_trend_contract() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    # Trend modal and native SVG element exist offline without external chart libraries
    assert 'id="kpi-good-deals"' in html
    assert 'id="trend-modal"' in html
    assert 'id="trend-svg"' in html
    for hours in ("24", "72", "168", "720"):
        assert f'data-hours="{hours}"' in html

    # Safe SVG namespace reuse (no hardcoded http:// URI), request generation guard,
    # decimal percent formatting, and reference-section good-deal suppression
    assert "svg.namespaceURI" in js
    assert "document.createElementNS(ns, tag)" in js
    assert "generation !== state.generation.history" in js
    assert "/api/v1/history?" in js
    assert "buildDealInline(offer, false)" in js
    assert "buildDealInline(offer, true)" in js
    assert "formatPercent(" in js
    assert "Math.abs(s - prevPricedEnd) <= 1000" in js
    assert "当前窗口暂无有效历史实价（缺测与缺货段绝不填零）" in js
    assert 'id="ref-section"' in html and "<details" in html and "<summary" in html
    assert 'id="ref-toggle-btn"' in html and 'id="ref-body-wrap"' in html
    assert "/static/app.js?v=" in html and "/static/styles.css?v=" in html
    assert "syncRefCollapse()" in js and ".chip[data-minutes]" in js
    assert 'id="ref-toggle-btn"' in html and 'id="ref-body-wrap"' in html
    assert "syncRefCollapse()" in js and ".chip[data-minutes]" in js

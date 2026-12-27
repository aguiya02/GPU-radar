import shutil
import subprocess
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
    assert "badge_eligible" in js
    assert "formatPercent(" in js
    assert "Math.abs(s - prevPricedEnd) <= 1000" in js
    assert "当前窗口暂无有效历史实价（缺测与缺货段绝不填零）" in js
    assert 'id="ref-section"' in html and "<details" in html and "<summary" in html
    assert 'id="ref-toggle-btn"' in html and 'id="ref-body-wrap"' in html
    assert "/static/app.js?v=" in html and "/static/styles.css?v=" in html
    assert "syncRefCollapse()" in js and ".chip[data-minutes]" in js


def test_p1_03_trend_modal_clears_stale_dom_and_withdraws_live_state_on_disconnect() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    assert "function clearTrendBody(" in js
    assert "function invalidateTrendLiveState(" in js
    assert "function trendBindingKey(" in js
    assert 'invalidateTrendLiveState("实时流断开重连中")' in js
    assert "function renderRowsBatched(" in js
    assert "?v=20261225h" in html

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    harness = r"""
const fs = require("fs");
const vm = require("vm");

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...xs) { xs.forEach((x) => this.set.add(x)); }
  remove(...xs) { xs.forEach((x) => this.set.delete(x)); }
  toggle(x, force) {
    if (force === undefined) {
      if (this.set.has(x)) this.set.delete(x); else this.set.add(x);
    } else if (force) this.set.add(x); else this.set.delete(x);
  }
  contains(x) { return this.set.has(x); }
}

class FakeElement {
  constructor(tag, id = "") {
    this.tagName = tag.toUpperCase();
    this.id = id;
    const svgNs = "http://www.w3.org/2000/svg";
    const htmlNs = "http://www.w3.org/1999/xhtml";
    this.namespaceURI = tag === "svg" ? svgNs : htmlNs;
    this.children = [];
    this.attrs = {};
    this.dataset = {};
    this.classList = new FakeClassList();
    this.listeners = {};
    this.textContent = "";
    this.value = "";
    this.className = "";
    this.open = false;
    this.style = {};
  }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  closest() { return null; }
  appendChild(c) { this.children.push(c); return c; }
  prepend(...cs) { this.children.unshift(...cs); }
  remove() {}
  replaceChildren(...cs) { this.children = [...cs]; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  dispatch(ev, payload = {}) { (this.listeners[ev] || []).forEach((fn) => fn(payload)); }
}

const ids = [
  "mode-badge", "sse-badge", "sse-text", "last-updated", "refresh-btn", "toast-bar",
  "health-grid", "runtime-input", "gpu-filter", "gpu-model-list", "count-filter",
  "max-cost-filter", "section-filter", "apply-filter-btn", "reset-filter-btn", "kpi-live",
  "kpi-good-deals", "kpi-lowest", "kpi-unranked", "kpi-reference", "kpi-intents",
  "live-count-badge", "live-subtitle", "live-tbody", "unranked-section",
  "unranked-count-badge", "unranked-tbody", "ref-section", "ref-count-badge",
  "ref-toggle-btn", "ref-body-wrap", "ref-tbody", "notify-status-hint", "intent-form",
  "intent-gpu", "intent-count", "intent-runtime", "intent-budget", "intent-vram",
  "intent-error", "intent-list", "clear-events-btn", "event-log", "trend-modal",
  "trend-title", "trend-subtitle", "trend-windows", "trend-close-btn", "trend-summary",
  "trend-reasons", "trend-hover-readout", "trend-svg", "trend-note",
  "trend-window-range", "trend-tbody"
];
const elements = Object.fromEntries(
  ids.map((id) => [id, new FakeElement(id === "trend-svg" ? "svg" : "div", id)])
);
elements["runtime-input"].value = "120";
elements["section-filter"].value = "all";
elements["trend-modal"].classList.add("hidden");

const docListeners = {};
const trendChips = [24, 72, 168, 720].map((h) => {
  const c = new FakeElement("button");
  c.dataset.hours = String(h);
  return c;
});
const minuteChips = [60, 120].map((m) => {
  const c = new FakeElement("button");
  c.dataset.minutes = String(m);
  return c;
});

const document = {
  hidden: false,
  getElementById: (id) => elements[id] || null,
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  querySelectorAll: (sel) => {
    if (sel === "#trend-windows .chip") return trendChips;
    if (sel === ".chip[data-minutes]") return minuteChips;
    return [];
  },
  addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
};

let sseInstance = null;
class FakeEventSource {
  constructor(url) { this.url = url; this.listeners = {}; sseInstance = this; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  close() {}
}

let pendingHistoryResolvers = [];
let historyBehavior = "immediate";

function makeTrendPayload(configHash, price) {
  return {
    source: "a".repeat(64),
    config_hash: configHash,
    window_start: "2026-12-18T00:00:00Z",
    window_end: "2026-12-25T00:00:00Z",
    window_hours: 168,
    price_unit: "cny_per_hour",
    deal: {
      is_good_deal: true,
      current_price: price,
      weighted_mean: "2.000000",
      p20: "1.900000",
      query_coverage: "0.9500",
      price_coverage: "0.9500",
      priced_seconds: 100000,
      window_hours: 168,
      reasons: [],
    },
    intervals: [
      {
        start: "2026-12-24T00:00:00Z",
        end: "2026-12-25T00:00:00Z",
        availability: "available",
        price,
      },
    ],
    truncated: false,
  };
}

const sampleOffers = {
  runtime_minutes: 120,
  live: [
    {
      source: "a".repeat(64), config_hash: "cfg-A", provider: "gpuhome", region: "华东",
      gpu_model_norm: "RTX 4090", gpu_count: 1, vram_gb: 24, raw_price: "1.80",
      currency: "CNY", price_basis: "per_gpu", effective_task_cost: "3.60",
      billed_minutes: 120, access_mode: "PUBLIC", stock_level: "S3", price_level: "P2",
      availability: "available", available_count: 2, count_unit: "machine",
      ranked: true, evidence_live: true, reasons: [],
      fetched_at: "2026-12-25T00:00:00Z", stock_expires_at: "2099-01-01T00:00:00Z",
      price_expires_at: "2099-01-01T00:00:00Z", expires_at: "2099-01-01T00:00:00Z",
      deal: {
        is_good_deal: true, current_price: "1.800000", p20: "1.900000",
        weighted_mean: "2.000000", query_coverage: "0.95", price_coverage: "0.95",
        priced_seconds: 100000, reasons: [],
      },
    },
    {
      source: "a".repeat(64), config_hash: "cfg-B", provider: "aigalaxy", region: "上海",
      gpu_model_norm: "A100", gpu_count: 1, vram_gb: 40, raw_price: "2.75",
      currency: "CNY", price_basis: "per_gpu", effective_task_cost: "5.50",
      billed_minutes: 120, access_mode: "PUBLIC", stock_level: "S3", price_level: "P2",
      availability: "available", available_count: 3, count_unit: "configuration",
      ranked: true, evidence_live: true, reasons: [],
      fetched_at: "2026-12-25T00:00:00Z", stock_expires_at: "2099-01-01T00:00:00Z",
      price_expires_at: "2099-01-01T00:00:00Z", expires_at: "2099-01-01T00:00:00Z",
      deal: {
        is_good_deal: false, current_price: "2.750000", p20: "2.500000",
        weighted_mean: "2.600000", query_coverage: "0.95", price_coverage: "0.95",
        priced_seconds: 100000, reasons: ["above_p20"],
      },
    },
  ],
  unranked: [
    {
      source: "a".repeat(64), config_hash: "cfg-U", provider: "matpool", region: "1区",
      gpu_model_norm: "RTX 4090", gpu_count: 1, vram_gb: 24, raw_price: "1.80",
      currency: "CNY", price_basis: "per_gpu", effective_task_cost: null,
      billed_minutes: 120, access_mode: "PUBLIC", stock_level: "S2", price_level: "P2",
      availability: "available", available_count: null, count_unit: null,
      ranked: false, evidence_live: true, bucket: "unranked", missing: ["one_off_cost"],
      reasons: [], fetched_at: "2026-12-25T00:00:00Z",
      stock_expires_at: "2099-01-01T00:00:00Z", price_expires_at: "2099-01-01T00:00:00Z",
      expires_at: "2099-01-01T00:00:00Z",
      deal: {
        is_good_deal: true, badge_eligible: false, current_price: "1.800000", p20: "1.900000",
        weighted_mean: "2.000000", query_coverage: "0.95", price_coverage: "0.95",
        priced_seconds: 100000, reasons: [],
      },
    },
  ],
  reference: [
    {
      source: "a".repeat(64), config_hash: "cfg-R", provider: "xiangongyun", region: "北京",
      gpu_model_norm: "RTX 4090", gpu_count: 1, vram_gb: 24, raw_price: "1.80",
      currency: "CNY", price_basis: "per_gpu", effective_task_cost: "3.60",
      billed_minutes: 120, access_mode: "PUBLIC", stock_level: "S2", price_level: "P2",
      availability: "unavailable", available_count: null, count_unit: null,
      ranked: false, evidence_live: false, bucket: "reference", reasons: ["availability"],
      fetched_at: "2026-12-25T00:00:00Z",
      stock_expires_at: "2099-01-01T00:00:00Z", price_expires_at: "2099-01-01T00:00:00Z",
      expires_at: "2099-01-01T00:00:00Z",
      deal: {
        is_good_deal: true, badge_eligible: false, current_price: null, p20: "1.900000",
        weighted_mean: "2.000000", query_coverage: "0.95", price_coverage: "0.95",
        priced_seconds: 100000, reasons: ["missing_current_price"],
      },
    },
  ],
};

async function fetch(url) {
  if (url.startsWith("/api/v1/health")) {
    return {
      ok: true, status: 200,
      json: async () => ({
        mode: "watch", mock: false, providers: [],
        notifications: {
          desktop: { enabled: true, reason: "ok" },
          wechat: { enabled: true, reason: "ok" },
        },
      }),
    };
  }
  if (url.startsWith("/api/v1/offers")) {
    return { ok: true, status: 200, json: async () => sampleOffers };
  }
  if (url.startsWith("/api/v1/intents")) {
    return { ok: true, status: 200, json: async () => [] };
  }
  if (url.startsWith("/api/v1/history")) {
    const q = new URLSearchParams(url.split("?")[1]);
    const cfg = q.get("config_hash");
    if (historyBehavior === "fail_B" && cfg === "cfg-B") {
      return { ok: false, status: 500, json: async () => ({ detail: "boom" }) };
    }
    if (historyBehavior === "defer") {
      return await new Promise((resolve) => pendingHistoryResolvers.push({ cfg, resolve }));
    }
    const p = cfg === "cfg-A" ? "1.800000" : "2.750000";
    return { ok: true, status: 200, json: async () => makeTrendPayload(cfg, p) };
  }
  throw new Error("Unexpected URL: " + url);
}

const sandbox = {
  document,
  window: { setTimeout, clearTimeout },
  setTimeout, clearTimeout,
  EventSource: FakeEventSource,
  fetch, URL, URLSearchParams, Date, Math, Number, String, Array, Object,
  Set, Map, JSON, Error, Promise, encodeURIComponent,
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);

function findTrendButtons(root, out = []) {
  if (!root || !root.children) return out;
  if (root.tagName === "BUTTON" && root.textContent === "价格趋势") out.push(root);
  for (const c of root.children) findTrendButtons(c, out);
  return out;
}

function collectText(root, out = []) {
  if (!root) return out;
  if (root.textContent) out.push(root.textContent);
  for (const c of root.children || []) collectText(c, out);
  return out;
}

(async () => {
  await docListeners["DOMContentLoaded"][0]();
  await new Promise((r) => setTimeout(r, 20));
  const btns = findTrendButtons(elements["live-tbody"]);
  if (btns.length !== 2) {
    const toasts = elements["toast-bar"].children.map((t) =>
      t.children.map((c) => c.textContent).join(" ")
    );
    throw new Error("Expected 2 trend buttons, got " + btns.length + " " + JSON.stringify(toasts));
  }

  // P1-02: Only ranked+live shows good-deal badge and counts in KPI; unranked & reference do not
  if (elements["kpi-good-deals"].textContent !== "1") {
    throw new Error("KPI good deals should be 1, got " + elements["kpi-good-deals"].textContent);
  }
  const liveText = collectText(elements["live-tbody"]).join("|");
  const unrankedText = collectText(elements["unranked-tbody"]).join("|");
  const refText = collectText(elements["ref-tbody"]).join("|");
  if (!liveText.includes("近 7 天好价")) throw new Error("Live good deal badge missing");
  if (unrankedText.includes("近 7 天好价")) throw new Error("Unranked must not show good badge");
  if (refText.includes("近 7 天好价")) throw new Error("Reference must not show good badge");

  // P1-02 modal: opening trend from unranked must NOT highlight .good and must explain base price
  const unrankedBtns = findTrendButtons(elements["unranked-tbody"]);
  if (unrankedBtns.length !== 1) throw new Error("Expected 1 unranked trend button");
  unrankedBtns[0].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (elements["trend-summary"].children[0].className.includes("good")) {
    throw new Error("Unranked trend modal must not highlight good deal");
  }
  const unrankedModalText = collectText(elements["trend-summary"]).join("|");
  if (!unrankedModalText.includes("不标可比好价") || !unrankedModalText.includes("基础价")) {
    throw new Error("Unranked modal missing base-price disclaimer: " + unrankedModalText);
  }
  elements["trend-close-btn"].dispatch("click");

  // 1. Open A -> renders SVG & good deal
  btns[0].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (elements["trend-svg"].children.length === 0) throw new Error("A did not render SVG");
  if (!elements["trend-summary"].children[0].className.includes("good")) {
    throw new Error("A missing good class");
  }

  // 2. Close A, open B while B fails -> SVG & summary MUST be empty under B title
  elements["trend-close-btn"].dispatch("click");
  if (elements["trend-svg"].children.length !== 0) throw new Error("Close did not clear SVG");
  historyBehavior = "fail_B";
  btns[1].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (!elements["trend-title"].textContent.includes("A100")) throw new Error("Title not B");
  if (elements["trend-svg"].children.length !== 0) throw new Error("Stale A SVG leaked");
  if (elements["trend-summary"].children.length !== 0) throw new Error("Stale A summary leaked");
  if (!elements["trend-subtitle"].textContent.includes("加载失败")) {
    throw new Error("Missing error subtitle");
  }

  // 3. Open A cleanly, then SSE disconnect -> withdraws current price & good deal
  historyBehavior = "immediate";
  btns[0].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  sseInstance.onerror();
  if (elements["trend-summary"].children[0].className.includes("good")) {
    throw new Error("Good deal not withdrawn on SSE error");
  }
  if (!elements["trend-subtitle"].textContent.includes("已撤下实时现价与好价判定")) {
    throw new Error("Missing disconnect notice");
  }
  if (!elements["trend-subtitle"].textContent.includes("cfg-A")) {
    throw new Error("Missing source/config label");
  }

  // 4. Out-of-order response (A after B opened) & response after close must be ignored
  historyBehavior = "defer";
  pendingHistoryResolvers = [];
  btns[0].dispatch("click");
  btns[1].dispatch("click");
  if (pendingHistoryResolvers.length !== 2) throw new Error("Expected 2 deferred requests");
  pendingHistoryResolvers[0].resolve({
    ok: true, status: 200, json: async () => makeTrendPayload("cfg-A", "1.800000"),
  });
  await new Promise((r) => setTimeout(r, 15));
  if (elements["trend-svg"].children.length !== 0) throw new Error("Out-of-order A rendered");
  elements["trend-close-btn"].dispatch("click");
  pendingHistoryResolvers[1].resolve({
    ok: true, status: 200, json: async () => makeTrendPayload("cfg-B", "2.750000"),
  });
  await new Promise((r) => setTimeout(r, 15));
  if (elements["trend-svg"].children.length !== 0) throw new Error("Post-close B rendered");

  process.stdout.write("DOM_OK");
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(  # noqa: S603
        [node, "-e", harness, str(STATIC_DIR / "app.js")],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    assert proc.stdout.strip() == "DOM_OK"


def test_v03_dashboard_theme_ticker_drawer_compare_and_cmd_palette() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    # Visual & engineering contracts: dual theme tokens, tabular-nums, new interactive IDs
    assert '[data-theme="dark"]' in css
    assert "tabular-nums" in css
    for element_id in (
        "theme-toggle-btn",
        "cmd-trigger-btn",
        "cmd-modal",
        "cmd-input",
        "cmd-results",
        "market-ticker",
        "runtime-slider",
        "gpu-quick-chips",
        "active-filters",
        "compare-dock",
        "compare-drawer",
        "compare-body",
    ):
        assert f'id="{element_id}"' in html
    assert "divDecimal(" in js and "pctDeviationDecimal(" in js
    assert "/api/v1/health/probe" in js

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    harness = r"""
const fs = require("fs");
const vm = require("vm");

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...xs) { xs.forEach((x) => this.set.add(x)); }
  remove(...xs) { xs.forEach((x) => this.set.delete(x)); }
  toggle(x, force) {
    if (force === undefined) {
      if (this.set.has(x)) this.set.delete(x); else this.set.add(x);
    } else if (force) this.set.add(x); else this.set.delete(x);
  }
  contains(x) { return this.set.has(x); }
}

class FakeElement {
  constructor(tag, id = "") {
    this.tagName = tag.toUpperCase();
    this.id = id;
    const svgNs = "http://www.w3.org/2000/svg";
    const htmlNs = "http://www.w3.org/1999/xhtml";
    this.namespaceURI = tag === "svg" ? svgNs : htmlNs;
    this.children = [];
    this.parentNode = null;
    this.attrs = {};
    this.dataset = {};
    this.classList = new FakeClassList();
    this.listeners = {};
    this.textContent = "";
    this.value = "";
    this.className = "";
    this.open = false;
    this.checked = false;
    this.disabled = false;
    this.isConnected = true;
    this.style = {};
  }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get nextElementSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.children.indexOf(this);
    return i >= 0 ? (this.parentNode.children[i + 1] || null) : null;
  }
  get nextSibling() { return this.nextElementSibling; }
  closest() { return null; }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  prepend(...cs) { cs.forEach((c) => { c.parentNode = this; }); this.children.unshift(...cs); }
  after(c) {
    if (!this.parentNode) return;
    const i = this.parentNode.children.indexOf(this);
    if (i >= 0) { c.parentNode = this.parentNode; this.parentNode.children.splice(i + 1, 0, c); }
  }
  remove() {
    if (!this.parentNode) return;
    const i = this.parentNode.children.indexOf(this);
    if (i >= 0) this.parentNode.children.splice(i, 1);
    this.parentNode = null;
  }
  replaceChildren(...cs) {
    this.children.forEach((c) => { c.parentNode = null; });
    this.children = [];
    cs.forEach((c) => this.appendChild(c));
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  dispatch(ev, payload = {}) {
    const e = { target: this, preventDefault() {}, stopPropagation() {}, ...payload };
    (this.listeners[ev] || []).forEach((fn) => fn(e));
  }
  focus() {}
}

const ids = [
  "mode-badge", "sse-badge", "sse-text", "last-updated", "refresh-btn", "refresh-btn-label",
  "theme-toggle-btn", "theme-icon-sun", "theme-icon-moon", "cmd-trigger-btn",
  "toast-bar", "health-grid", "market-ticker", "runtime-input", "runtime-slider",
  "runtime-slider-readout", "gpu-filter", "gpu-model-list", "gpu-quick-chips",
  "active-filters", "count-filter", "max-cost-filter", "section-filter",
  "apply-filter-btn", "reset-filter-btn", "kpi-live", "kpi-good-deals", "kpi-lowest",
  "kpi-unranked", "kpi-reference", "kpi-intents", "live-count-badge", "live-subtitle",
  "live-tbody", "unranked-section", "unranked-count-badge", "unranked-tbody",
  "ref-section", "ref-count-badge", "ref-toggle-btn", "ref-body-wrap", "ref-tbody",
  "notify-status-hint", "notify-dnd-note", "intent-form", "intent-gpu", "intent-count",
  "intent-runtime", "intent-budget", "intent-vram", "intent-error", "intent-list",
  "clear-events-btn", "event-log", "compare-dock", "compare-count", "compare-chips",
  "compare-clear-btn", "compare-open-btn", "compare-drawer", "compare-drawer-sub",
  "compare-close-btn", "compare-body", "cmd-modal", "cmd-input", "cmd-results",
  "trend-modal", "trend-title", "trend-subtitle", "trend-windows", "trend-close-btn",
  "trend-summary", "trend-reasons", "trend-hover-readout", "trend-svg", "trend-note",
  "trend-window-range", "trend-tbody"
];
const elements = Object.fromEntries(
  ids.map((id) => [id, new FakeElement(id === "trend-svg" ? "svg" : "div", id)])
);
elements["runtime-input"].value = "120";
elements["section-filter"].value = "all";
elements["trend-modal"].classList.add("hidden");
elements["compare-dock"].classList.add("hidden");
elements["compare-drawer"].classList.add("hidden");
elements["cmd-modal"].classList.add("hidden");

const docEl = new FakeElement("html");
const docListeners = {};
const sortBtns = ["vram", "unit_price", "cost", "value"].map((k) => {
  const b = new FakeElement("button");
  b.dataset.sortKey = k;
  return b;
});
const trendChips = [24, 72, 168, 720].map((h) => {
  const c = new FakeElement("button");
  c.dataset.hours = String(h);
  return c;
});
const minuteChips = [60, 120].map((m) => {
  const c = new FakeElement("button");
  c.dataset.minutes = String(m);
  return c;
});

const storage = new Map();
const localStorage = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, String(v)),
};

const document = {
  hidden: false,
  documentElement: docEl,
  activeElement: null,
  getElementById: (id) => elements[id] || null,
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  querySelectorAll: (sel) => {
    if (sel === "#trend-windows .chip") return trendChips;
    if (sel === ".chip[data-minutes]") return minuteChips;
    if (sel === ".sort-btn") return sortBtns;
    return [];
  },
  addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
};

class FakeEventSource {
  constructor() {}
  addEventListener() {}
  close() {}
}

let probedSource = null;
const redSource = "b".repeat(64);
const sampleOffers = {
  runtime_minutes: 120,
  live: [
    {
      source: "a".repeat(64), offer_id: "o-1", config_hash: "cfg-A", provider: "gpuhome",
      product: "智川云", region: "华东", zone: "A区",
      gpu_model_norm: "RTX 4090", gpu_count: 1, vram_gb: 24,
      cpu: "16核 Xeon", ram_gb: 64, disk_gb: 100, driver: "550.90",
      raw_price: "1.80", currency: "CNY", billing_type: "on_demand", price_basis: "per_gpu",
      billing_granularity: 1, minimum_duration: 0, setup_time_estimate: 2,
      effective_task_cost: "3.60", billed_minutes: 120, estimate_status: "exact",
      disk_note: "含系统盘30G", extra_costs: { included_items: ["disk_cost"] },
      access_mode: "PUBLIC", stock_level: "S3", price_level: "P2",
      availability: "available", available_count: 2, count_unit: "machine",
      ranked: true, evidence_live: true, reasons: [], version: 5,
      fetched_at: "2026-12-25T00:00:00Z", stock_expires_at: "2099-01-01T00:00:00Z",
      price_expires_at: "2099-01-01T00:00:00Z", expires_at: "2099-01-01T00:00:00Z",
      deal: {
        is_good_deal: true, badge_eligible: true, current_price: "1.800000", p20: "1.900000",
        weighted_mean: "2.000000", query_coverage: "0.95", price_coverage: "0.95",
        priced_seconds: 100000, reasons: [],
      },
    },
    {
      source: "a".repeat(64), offer_id: "o-2", config_hash: "cfg-B", provider: "aigalaxy",
      product: "智星云", region: "上海",
      gpu_model_norm: "A100", gpu_count: 2, vram_gb: 40,
      cpu: "32核 EPYC", ram_gb: 128, disk_gb: 200, driver: "535.129",
      raw_price: "2.75", currency: "CNY", billing_type: "on_demand", price_basis: "per_gpu",
      billing_granularity: 5, minimum_duration: 0, setup_time_estimate: 0,
      effective_task_cost: "11.00", billed_minutes: 120, estimate_status: "exact",
      access_mode: "PUBLIC", stock_level: "S3", price_level: "P2", same_host: true,
      availability: "available", available_count: 3, count_unit: "configuration",
      ranked: true, evidence_live: true, reasons: [], version: 5,
      fetched_at: "2026-12-25T00:00:00Z", stock_expires_at: "2099-01-01T00:00:00Z",
      price_expires_at: "2099-01-01T00:00:00Z", expires_at: "2099-01-01T00:00:00Z",
      deal: {
        is_good_deal: true, badge_eligible: true, current_price: "5.500000", p20: "5.600000",
        weighted_mean: "6.000000", query_coverage: "0.95", price_coverage: "0.95",
        priced_seconds: 100000, reasons: [],
      },
    },
  ],
  unranked: [],
  reference: [],
};

async function fetch(url, opts = {}) {
  if (url === "/api/v1/health") {
    return {
      ok: true, status: 200,
      json: async () => ({
        mode: "watch", mock: true,
        providers: [
          {
            source: redSource, product: "矩池云", region: "北京", endpoint: "/api",
            status: "red", auth_status: "public", consecutive_failures: 3,
            success_rate_24h: "0.5", latency_p95: 320, data_age_seconds: 45,
          },
        ],
        notifications: {
          desktop: { enabled: true, reason: "ok" },
          wechat: { enabled: false, reason: "missing_wechat_credentials" },
        },
      }),
    };
  }
  if (url === "/api/v1/health/probe") {
    probedSource = JSON.parse(opts.body).source;
    return { ok: true, status: 200, json: async () => ({ status: "ok", version: 6 }) };
  }
  if (url.startsWith("/api/v1/offers")) {
    return { ok: true, status: 200, json: async () => sampleOffers };
  }
  if (url.startsWith("/api/v1/intents")) {
    return { ok: true, status: 200, json: async () => [] };
  }
  throw new Error("Unexpected URL: " + url);
}

const sandbox = {
  document, localStorage,
  window: { setTimeout, clearTimeout },
  setTimeout, clearTimeout,
  EventSource: FakeEventSource,
  fetch, URL, URLSearchParams, Date, Math, Number, String, Array, Object,
  Set, Map, JSON, Error, Promise, encodeURIComponent,
};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);

function findNodes(root, pred, out = []) {
  if (!root) return out;
  if (pred(root)) out.push(root);
  for (const c of root.children || []) findNodes(c, pred, out);
  return out;
}

function collectText(root, out = []) {
  if (!root) return out;
  if (root.textContent) out.push(root.textContent);
  for (const c of root.children || []) collectText(c, out);
  return out;
}

(async () => {
  await docListeners["DOMContentLoaded"][0]();
  await new Promise((r) => setTimeout(r, 20));

  // 1. Theme toggle persists to localStorage and updates data-theme
  if (docEl.getAttribute("data-theme") !== "light") throw new Error("Initial theme not light");
  elements["theme-toggle-btn"].dispatch("click");
  if (docEl.getAttribute("data-theme") !== "dark") throw new Error("Theme did not toggle dark");
  if (storage.get("gpu_radar_theme") !== "dark") throw new Error("Theme not saved");

  // 2. Red health card exposes manual probe button calling /api/v1/health/probe
  const probeBtns = findNodes(
    elements["health-grid"],
    (n) => n.tagName === "BUTTON" && n.textContent === "人工探测"
  );
  if (probeBtns.length !== 1) throw new Error("Red probe button missing");
  probeBtns[0].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (probedSource !== redSource) throw new Error("Probe did not call backend with source");

  // 3. Market ticker shows real deviation (-10% vs 7-day weighted mean)
  const tickerText = collectText(elements["market-ticker"]).join("|");
  if (!tickerText.includes("RTX 4090") || !tickerText.includes("-10%")) {
    throw new Error("Ticker missing real deviation: " + tickerText);
  }

  // 4. Multi-card P2-01 scope note rendered on 2-card A100 row
  const liveText = collectText(elements["live-tbody"]).join("|");
  if (!liveText.includes("整配置/时")) {
    throw new Error("Multi-card scope label missing: " + liveText);
  }

  // 5. Clicking row expands inline hardware inspection drawer with real API fields
  const rows = elements["live-tbody"].children;
  rows[0].dispatch("click");
  const detailRows = findNodes(elements["live-tbody"], (n) => n.className.includes("detail-row"));
  if (detailRows.length !== 1) throw new Error("Hardware drawer did not expand");
  const drawerText = collectText(detailRows[0]).join("|");
  if (
    !drawerText.includes("16核 Xeon") ||
    !drawerText.includes("550.90") ||
    !drawerText.includes("含系统盘30G")
  ) {
    throw new Error("Hardware drawer missing real fields: " + drawerText);
  }

  // 6. Selecting 2 checkboxes raises compare dock and computes exact decimal VRAM costs
  const checks = findNodes(
    elements["live-tbody"],
    (n) => n.tagName === "INPUT" && n.className === "row-check"
  );
  if (checks.length !== 2) throw new Error("Expected 2 compare checkboxes");
  checks[0].checked = true;
  checks[0].dispatch("change");
  checks[1].checked = true;
  checks[1].dispatch("change");
  if (elements["compare-dock"].classList.contains("hidden")) {
    throw new Error("Compare dock did not rise");
  }
  elements["compare-open-btn"].dispatch("click");
  const cmpText = collectText(elements["compare-body"]).join("|");
  if (!cmpText.includes("¥0.075") || !cmpText.includes("¥0.06875") || !cmpText.includes("+¥7.40")) {
    throw new Error("Compare drawer exact decimal mismatch: " + cmpText);
  }
  docListeners["keydown"][0]({ key: "Escape", preventDefault() {} });
  if (!elements["compare-drawer"].classList.contains("hidden")) {
    throw new Error("Compare drawer did not close on Escape");
  }

  // 7. Sorting by VRAM desc puts 2x40GB A100 first
  sortBtns[0].dispatch("click");
  const firstRowText = collectText(elements["live-tbody"].children[0]).join("|");
  if (!firstRowText.includes("A100")) throw new Error("VRAM desc sort failed: " + firstRowText);

  // 8. Command palette opens on '/' and populates matches
  docListeners["keydown"][0]({ key: "/", preventDefault() {} });
  if (elements["cmd-modal"].classList.contains("hidden")) {
    throw new Error("Cmd palette did not open on /");
  }
  const cmdText = collectText(elements["cmd-results"]).join("|");
  if (!cmdText.includes("RTX 4090") || !cmdText.includes("智川云")) {
    throw new Error("Cmd palette missing items: " + cmdText);
  }

  process.stdout.write("V03_OK");
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(  # noqa: S603
        [node, "-e", harness, str(STATIC_DIR / "app.js")],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node v0.3 harness failed: {proc.stderr}"
    assert proc.stdout.strip() == "V03_OK"

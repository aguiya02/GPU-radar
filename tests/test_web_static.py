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
    assert "?v=20261230j" in html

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
    assert "html.theme-switching" in css
    assert "::view-transition-old(root)" in css
    assert "startViewTransition" in js
    assert ".health-grid.collapsed .health-card:nth-child(n + 5)" in css
    assert "tabular-nums" in css
    for element_id in (
        "theme-toggle-btn",
        "health-toggle-btn",
        "health-summary-pill",
        "relay-provider-count",
        "cmd-trigger-btn",
        "cmd-modal",
        "cmd-input",
        "cmd-close-btn",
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
  "toast-bar", "health-grid", "health-toggle-btn", "health-summary-pill",
  "market-ticker", "runtime-input", "runtime-slider",
  "runtime-slider-readout", "gpu-filter", "gpu-model-list", "gpu-quick-chips",
  "active-filters", "count-filter", "max-cost-filter", "section-filter",
  "apply-filter-btn", "reset-filter-btn", "kpi-live", "kpi-good-deals", "kpi-lowest",
  "kpi-unranked", "kpi-reference", "kpi-intents", "live-count-badge", "live-subtitle",
  "live-tbody", "unranked-section", "unranked-count-badge", "unranked-tbody",
  "ref-section", "ref-count-badge", "ref-toggle-btn", "ref-body-wrap", "ref-tbody",
  "notify-status-hint", "notify-dnd-note", "intent-form", "intent-gpu-combobox", "intent-gpu",
  "intent-gpu-toggle", "intent-gpu-dropdown", "intent-count", "intent-runtime",
  "intent-budget", "intent-vram", "intent-error", "intent-list",
  "clear-events-btn", "event-log", "compare-dock", "compare-count", "compare-chips",
  "compare-clear-btn", "compare-open-btn", "compare-drawer", "compare-drawer-sub",
  "compare-close-btn", "compare-body", "cmd-modal", "cmd-input", "cmd-close-btn", "cmd-results",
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

  // 2. Health panel defaults collapsed with summary pill & toggles cleanly
  if (!elements["health-grid"].classList.contains("collapsed")) {
    throw new Error("Health grid should default to collapsed");
  }
  if (!elements["health-summary-pill"].textContent.includes("0/1 正常")) {
    throw new Error(
      "Health summary pill unexpected: " + elements["health-summary-pill"].textContent
    );
  }
  elements["health-toggle-btn"].dispatch("click");
  if (elements["health-grid"].classList.contains("collapsed")) {
    throw new Error("Health grid did not expand on toggle click");
  }
  if (elements["health-toggle-btn"].getAttribute("aria-expanded") !== "true") {
    throw new Error("Health toggle aria-expanded not updated");
  }
  if (storage.get("gpu_radar_health_expanded") !== "1") {
    throw new Error("Health expanded preference not persisted");
  }

  // 2b. Red health card exposes manual probe button calling /api/v1/health/probe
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

  // 5. Clicking rows expands inline drawer with full price, evidence, and hardware fields
  const rows = elements["live-tbody"].children.slice();
  if (rows[0].children.length !== 4) {
    throw new Error("Expected 4 compact columns on live row, got " + rows[0].children.length);
  }
  const logos = findNodes(
    rows[0],
    (n) => n.tagName === "IMG" && n.className === "provider-logo-img"
  );
  if (logos.length !== 1 || !String(logos[0].src || "").startsWith("/static/logos/")) {
    throw new Error("Expected local provider logo image on live row");
  }
  rows[0].dispatch("click");
  rows[1].dispatch("click");
  const detailRows = findNodes(elements["live-tbody"], (n) => n.className.includes("detail-row"));
  if (detailRows.length !== 2) throw new Error("Hardware drawers did not expand");
  const drawerText = collectText(detailRows[0]).join("|");
  if (
    !drawerText.includes("16核 Xeon") ||
    !drawerText.includes("550.90") ||
    !drawerText.includes("含系统盘30G") ||
    !drawerText.includes("¥1.80/卡时") ||
    !drawerText.includes("S3") ||
    !drawerText.includes("P2") ||
    !drawerText.includes("公开免登")
  ) {
    throw new Error("Expanded drawer missing full fields: " + drawerText);
  }

  // 6. Selecting 2 checkboxes inside expanded drawers raises compare dock & computes decimal costs
  const checks = findNodes(
    elements["live-tbody"],
    (n) => n.tagName === "INPUT" && n.className === "row-check"
  );
  if (checks.length !== 2) throw new Error("Expected 2 compare checkboxes in expanded drawers");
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

  // 8. Command palette opens on '/', has no default highlight until chosen, highlights selected GPU
  docListeners["keydown"][0]({ key: "/", preventDefault() {} });
  if (elements["cmd-modal"].classList.contains("hidden")) {
    throw new Error("Cmd palette did not open on /");
  }
  const cmdText = collectText(elements["cmd-results"]).join("|");
  if (!cmdText.includes("RTX 4090") || !cmdText.includes("智川云")) {
    throw new Error("Cmd palette missing items: " + cmdText);
  }
  const initialHighlighted = elements["cmd-results"].children.filter(
    (c) => c.className.includes("active") || c.className.includes("selected")
  );
  if (initialHighlighted.length !== 0) {
    throw new Error("Cmd palette should not pre-highlight when nothing is selected");
  }
  const rtxItem = elements["cmd-results"].children.find((c) => {
    const t = collectText(c).join("|");
    return t.includes("RTX 4090") && t.includes("卡型筛选");
  });
  if (!rtxItem) throw new Error("Cmd palette missing RTX 4090 model item");
  rtxItem.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  docListeners["keydown"][0]({ key: "/", preventDefault() {} });
  const selectedAfter = elements["cmd-results"].children.filter(
    (c) => c.className.includes("selected")
  );
  if (selectedAfter.length !== 1 || !collectText(selectedAfter[0]).join("|").includes("RTX 4090")) {
    throw new Error("Cmd palette did not highlight selected RTX 4090");
  }
  selectedAfter[0].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (elements["gpu-filter"].value !== "") {
    throw new Error("Re-clicking selected GPU did not clear gpu-filter");
  }
  docListeners["keydown"][0]({ key: "/", preventDefault() {} });
  elements["cmd-close-btn"].dispatch("click");
  if (!elements["cmd-modal"].classList.contains("hidden")) {
    throw new Error("Cmd close button did not close cmd-modal");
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


def test_p2_frontend_units_truncation_clipping_coverage_and_notifications() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    assert "swatch-trunc" in html and "swatch-trunc" in css
    assert ".notify-pill.err" in css and ".notify-meta" in css
    assert "formatCoverageDisplay(" in js
    assert "truncated-prefix" in js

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
    this.title = "";
    this.open = false;
    this.style = {};
  }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  closest() { return null; }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  prepend(...cs) { cs.forEach((c) => { c.parentNode = this; }); this.children.unshift(...cs); }
  remove() {}
  replaceChildren(...cs) {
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
}

const ids = [
  "mode-badge", "sse-badge", "sse-text", "last-updated", "refresh-btn", "refresh-btn-label",
  "toast-bar", "health-grid", "health-toggle-btn", "health-summary-pill",
  "market-ticker", "runtime-input", "runtime-slider",
  "runtime-slider-readout", "gpu-filter", "gpu-model-list", "gpu-quick-chips",
  "active-filters", "count-filter", "max-cost-filter", "section-filter",
  "apply-filter-btn", "reset-filter-btn", "kpi-live", "kpi-good-deals", "kpi-lowest",
  "kpi-unranked", "kpi-reference", "kpi-intents", "live-count-badge", "live-subtitle",
  "live-tbody", "unranked-section", "unranked-count-badge", "unranked-tbody",
  "ref-section", "ref-count-badge", "ref-toggle-btn", "ref-body-wrap", "ref-tbody",
  "notify-status-hint", "notify-dnd-note", "intent-form", "intent-gpu-combobox", "intent-gpu",
  "intent-gpu-toggle", "intent-gpu-dropdown", "intent-count", "intent-runtime",
  "intent-budget", "intent-vram", "intent-error", "intent-list",
  "clear-events-btn", "event-log", "compare-dock", "compare-count", "compare-chips",
  "compare-clear-btn", "compare-open-btn", "compare-drawer", "compare-drawer-sub",
  "compare-close-btn", "compare-body", "cmd-modal", "cmd-input", "cmd-close-btn", "cmd-results",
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

const docEl = new FakeElement("html");
const docListeners = {};
const trendChips = [24, 72, 168, 720].map((h) => {
  const c = new FakeElement("button");
  c.dataset.hours = String(h);
  return c;
});
const document = {
  hidden: false,
  documentElement: docEl,
  getElementById: (id) => elements[id] || null,
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  querySelectorAll: (sel) => (sel === "#trend-windows .chip" ? trendChips : []),
  addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
};

class FakeEventSource {
  constructor() {}
  addEventListener() {}
  close() {}
}

let healthPayload = {
  mode: "watch", mock: false, providers: [],
  notifications: {
    desktop: {
      enabled: true, configured: true, reason: "ok", queue_status: "running",
      last_accepted_at: "2026-12-27T04:00:00Z", pending_count: 0, unknown_count: 0,
      error_count: 0, delivery_state: "accepted", banner_visibility: "unknown",
    },
    wechat: {
      enabled: true, configured: true, reason: "ok", queue_status: "running",
      last_accepted_at: "2026-12-27T04:00:05Z", pending_count: 0, unknown_count: 0,
      error_count: 0, delivery_state: "accepted", banner_visibility: "unknown",
    },
  },
};

const baseOffer = {
  source: "a".repeat(64), billed_minutes: 120, access_mode: "PUBLIC",
  stock_level: "S3", price_level: "P2", availability: "available",
  available_count: 2, count_unit: "configuration", same_host: true,
  ranked: true, evidence_live: true, reasons: [], currency: "CNY",
  billing_type: "on_demand", fetched_at: "2026-12-27T00:00:00Z",
  stock_expires_at: "2099-01-01T00:00:00Z", price_expires_at: "2099-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
};

const sampleOffers = {
  runtime_minutes: 120,
  live: [
    {
      ...baseOffer, offer_id: "o-dual", config_hash: "cfg-dual", provider: "aigalaxy",
      region: "上海", gpu_model_norm: "RTX 4090", gpu_count: 2, vram_gb: 24,
      price_basis: "per_gpu", raw_price: "2.00", effective_task_cost: "8.00",
      deal: {
        is_good_deal: true, badge_eligible: true, price_unit: "cny_per_hour",
        current_price: "4.000000", p20: "4.000000", weighted_mean: "4.500000",
        query_coverage: "0.9500", price_coverage: "0.9500", priced_seconds: 100000, reasons: [],
      },
    },
    {
      ...baseOffer, offer_id: "o-mach", config_hash: "cfg-mach", provider: "gpuhome",
      region: "江苏", gpu_model_norm: "RTX 5090", gpu_count: 1, vram_gb: 32,
      price_basis: "per_machine", raw_price: "2.98", effective_task_cost: "5.96",
      deal: {
        is_good_deal: true, badge_eligible: true, price_unit: "cny_per_hour",
        current_price: "2.980000", p20: "3.000000", weighted_mean: "3.200000",
        query_coverage: "0.9500", price_coverage: "0.9500", priced_seconds: 100000, reasons: [],
      },
    },
    {
      ...baseOffer, offer_id: "o-pkg", config_hash: "cfg-pkg", provider: "matpool",
      region: "1区", gpu_model_norm: "A100", gpu_count: 1, vram_gb: 40,
      price_basis: "package", raw_price: null,
      package_terms: { package_price: "12.00", package_duration: 720 },
      effective_task_cost: "12.00",
      deal: {
        is_good_deal: true, badge_eligible: true, price_unit: "cny_per_package",
        current_price: "12.000000", p20: "12.500000", weighted_mean: "14.000000",
        query_coverage: "0.9500", price_coverage: "0.9500", priced_seconds: 100000, reasons: [],
      },
    },
  ],
  unranked: [],
  reference: [],
};

const T0 = Date.parse("2026-11-27T00:00:00Z");
const T1 = Date.parse("2026-12-27T00:00:00Z"); // 720h window
let historyMode = "sparse_p203";
const iso = (ms) => new Date(ms).toISOString();

function makeHistoryResponse() {
  if (historyMode === "sparse_p203") {
    // 720h window with two 60s priced segs separated by 2s gap, unpriced seg,
    // unavailable seg, and 60s terminal short seg ending at T1.
    const aStart = T0 + 10 * 3600 * 1000;
    const aEnd = aStart + 60 * 1000;
    const bStart = aEnd + 2 * 1000; // 2-second gap!
    const bEnd = bStart + 60 * 1000;
    const uStart = bEnd + 3600 * 1000;
    const uEnd = uStart + 60 * 1000;
    const oStart = uEnd + 3600 * 1000;
    const oEnd = oStart + 60 * 1000;
    const tailStart = T1 - 60 * 1000;
    return {
      source: "a".repeat(64), config_hash: "cfg-dual",
      window_start: iso(T0), window_end: iso(T1),
      window_hours: 720, price_unit: "cny_per_hour", truncated: false,
      deal: {
        is_good_deal: false, current_price: "2.000000", weighted_mean: "2.000000",
        p20: "2.000000", query_coverage: "0.8000", price_coverage: "0.8000",
        query_coverage_ok: false, price_coverage_ok: false,
        priced_seconds: 28800, window_hours: 720,
        reasons: ["low_query_coverage", "low_price_coverage"],
      },
      intervals: [
        { start: iso(aStart), end: iso(aEnd), availability: "available", price: "2.000000" },
        { start: iso(bStart), end: iso(bEnd), availability: "available", price: "2.500000" },
        { start: iso(uStart), end: iso(uEnd), availability: "available", price: null },
        { start: iso(oStart), end: iso(oEnd), availability: "unavailable", price: null },
        { start: iso(tailStart), end: iso(T1), availability: "available", price: "1.800000" },
      ],
    };
  }
  if (historyMode === "exact_80_ok") {
    return {
      source: "a".repeat(64), config_hash: "cfg-dual",
      window_start: iso(T0), window_end: iso(T1),
      window_hours: 720, price_unit: "cny_per_hour", truncated: false,
      deal: {
        is_good_deal: true, current_price: "2.000000", weighted_mean: "2.500000",
        p20: "2.000000", query_coverage: "0.8000", price_coverage: "0.8000",
        query_coverage_ok: true, price_coverage_ok: true,
        priced_seconds: 28800, window_hours: 720, reasons: [],
      },
      intervals: [
        { start: iso(T0), end: iso(T1), availability: "available", price: "2.000000" },
      ],
    };
  }
  // 2000-segment full-coverage truncated (or non-truncated) 720h payload (P2-02 + dense P2-03)
  const truncated = historyMode === "trunc_2000";
  const span = truncated ? 2000 * 60 * 1000 : (T1 - T0);
  const startBase = T1 - span;
  const step = Math.floor(span / 2000);
  const segs = [];
  for (let i = 0; i < 2000; i++) {
    const s = startBase + i * step;
    const e = i === 1999 ? T1 : s + step - (i === 500 ? 2000 : 0); // embed 2s gap at i=500
    const avail = i === 700 ? "unavailable" : "available";
    const price = i === 700 || i === 800 ? null : (i % 2 === 0 ? "1.000000" : "2.000000");
    segs.push({
      start: iso(s),
      end: iso(e),
      availability: avail,
      price,
    });
  }
  return {
    source: "a".repeat(64), config_hash: "cfg-dual",
    window_start: iso(T0), window_end: iso(T1),
    window_hours: 720, price_unit: "cny_per_hour", truncated,
    deal: {
      is_good_deal: true, current_price: "1.000000", weighted_mean: "1.500000", p20: "1.000000",
      query_coverage: "1.0000", price_coverage: "1.0000",
      query_coverage_ok: true, price_coverage_ok: true,
      priced_seconds: 2592000, window_hours: 720, reasons: [],
    },
    intervals: segs,
  };
}

async function fetch(url) {
  if (url === "/api/v1/health") {
    return { ok: true, status: 200, json: async () => healthPayload };
  }
  if (url === "/api/v1/refresh") {
    return { ok: true, status: 200, json: async () => ({ results: [{ status: "ok" }] }) };
  }
  if (url.startsWith("/api/v1/offers")) {
    return { ok: true, status: 200, json: async () => sampleOffers };
  }
  if (url.startsWith("/api/v1/intents")) {
    return { ok: true, status: 200, json: async () => [] };
  }
  if (url.startsWith("/api/v1/history")) {
    return { ok: true, status: 200, json: async () => makeHistoryResponse() };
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

  // P2-06: Configured + accepted state vs degraded queue state
  if (elements["notify-status-hint"].textContent !== "桌面 + 微信已配置") {
    throw new Error("Expected configured pill, got: " + elements["notify-status-hint"].textContent);
  }
  const dndText = elements["notify-dnd-note"].textContent;
  if (
    !dndText.includes("最近系统受理") ||
    !dndText.includes("横幅可见性未知") ||
    !dndText.includes("勿扰")
  ) {
    throw new Error("Missing P2-06 notification acceptance/visibility hint: " + dndText);
  }

  // Trigger degraded queue state via visibilitychange reload
  healthPayload = {
    mode: "watch", mock: false, providers: [],
    notifications: {
      desktop: {
        enabled: true, configured: true, reason: "ok", queue_status: "degraded",
        last_accepted_at: null, pending_count: 1, unknown_count: 1, error_count: 0,
        delivery_state: "degraded", banner_visibility: "unknown",
      },
      wechat: {
        enabled: true, configured: true, reason: "ok", queue_status: "running",
        last_accepted_at: "2026-12-27T04:00:05Z", pending_count: 0, unknown_count: 0,
        error_count: 0, delivery_state: "accepted", banner_visibility: "unknown",
      },
    },
  };
  elements["refresh-btn"].dispatch("click");
  await new Promise((r) => setTimeout(r, 30));
  if (elements["notify-status-hint"].textContent !== "通知队列异常") {
    throw new Error("Expected degraded pill, got: " + elements["notify-status-hint"].textContent);
  }
  if (!elements["notify-status-hint"].className.includes("err")) {
    throw new Error("Expected err class on degraded pill");
  }
  const degradedNote = elements["notify-dnd-note"].textContent;
  if (!degradedNote.includes("未决 1")) {
    throw new Error("Missing unknown_count in degraded note: " + degradedNote);
  }

  // P2-01: Dual-GPU, per_machine, and package scope tags + tooltips
  const liveText = collectText(elements["live-tbody"]).join("|");
  for (const tag of ["整配置/时", "整机/时", "每套餐"]) {
    if (!liveText.includes(tag)) throw new Error("Missing P2-01 scope tag: " + tag);
  }
  const dealInlines = findNodes(elements["live-tbody"], (n) => n.className === "deal-inline");
  const titles = dealInlines.map((n) => n.title).join("|");
  if (
    !titles.includes("整配置(2卡)/小时") ||
    !titles.includes("整机/小时") ||
    !titles.includes("每套餐")
  ) {
    throw new Error("Missing P2-01 tooltip units: " + titles);
  }

  // P2-03 + P2-04 (sparse 720h + 1us below 80% coverage)
  const trendBtns = findNodes(
    elements["live-tbody"],
    (n) => n.tagName === "BUTTON" && n.textContent === "价格趋势"
  );
  historyMode = "sparse_p203";
  trendBtns[0].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));

  // P2-04: 0.8000 with *_coverage_ok=false must render "略低于 80%" (not "80%")
  const sumText = collectText(elements["trend-summary"]).join("|");
  if (!sumText.includes("查 略低于 80%") || !sumText.includes("价 略低于 80%")) {
    throw new Error("P2-04 below-80 label mismatch: " + sumText);
  }

  // P2-03: Strict true-boundary clipping on price-seg, status-seg, 2s gap, and terminal segment
  const padL = 68, plotW = 668, plotRight = padL + plotW;
  const svg = elements["trend-svg"];
  const byKind = (k) => findNodes(svg, (n) => n.attrs["data-kind"] === k);
  const priceSegs = byKind("price-seg");
  const priceConns = byKind("price-conn");
  const statusSegs = byKind("status-seg");
  const gapSegs = byKind("gap-seg");
  if (priceSegs.length !== 3) throw new Error("Expected 3 priced segs, got " + priceSegs.length);
  if (priceConns.length !== 0) throw new Error("2s gap must have 0 vertical connectors");
  if (statusSegs.length !== 5) throw new Error("Expected 5 status segs, got " + statusSegs.length);
  if (gapSegs.length < 4) throw new Error("Expected gap-seg including 2s gap: " + gapSegs.length);

  // Verify first two priced segs (60s each, 2s apart) do NOT overshoot across the 2s gap
  const p0x2 = Number(priceSegs[0].attrs.x2);
  const p1x1 = Number(priceSegs[1].attrs.x1);
  if (!(p0x2 < p1x1)) {
    throw new Error(`P2-03 overshoot across 2s gap: seg0.x2=${p0x2} >= seg1.x1=${p1x1}`);
  }
  const p0Width = p0x2 - Number(priceSegs[0].attrs.x1);
  if (p0Width > 0.05) throw new Error("60s segment width inflated: " + p0Width);

  // Verify terminal 60s segment ends strictly at plotRight without overflow
  const tailX2 = Number(priceSegs[2].attrs.x2);
  if (tailX2 > plotRight + 0.001) throw new Error("Terminal seg overflowed plotRight: " + tailX2);
  for (const s of statusSegs) {
    const sw = Number(s.attrs.width);
    if (sw > 0.05) throw new Error("60s status bar inflated past true boundary: " + sw);
  }
  const allHits = [...byKind("hit"), ...byKind("status-hit")];
  for (const h of allHits) {
    const hx = Number(h.attrs.x), hw = Number(h.attrs.width);
    if (hx < padL - 0.001 || hx + hw > plotRight + 0.001) {
      throw new Error(`Hit rect escaped plot bounds: x=${hx}, w=${hw}`);
    }
  }

  // P2-04: exact 80% ok renders "查 80%" and "价 80%"
  historyMode = "exact_80_ok";
  trendChips[3].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const okSumText = collectText(elements["trend-summary"]).join("|");
  if (
    !okSumText.includes("查 80%") ||
    !okSumText.includes("价 80%") ||
    okSumText.includes("略低于")
  ) {
    throw new Error("P2-04 exact-80 label mismatch: " + okSumText);
  }

  // P2-02: 2000-segment truncated vs non-truncated + dense aggregation
  historyMode = "trunc_2000";
  trendChips[2].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const truncSub = elements["trend-subtitle"].textContent;
  if (
    !truncSub.includes("已展示最近 2000 段") ||
    !truncSub.includes("较早区间未展示") ||
    truncSub.includes("共 2000 段")
  ) {
    throw new Error("P2-02 truncated subtitle misleading: " + truncSub);
  }
  const truncPrefixes = byKind("truncated-prefix");
  const truncTracks = byKind("truncated-track");
  if (truncPrefixes.length !== 1 || truncTracks.length !== 1) {
    throw new Error("P2-02 truncated prefix or track missing");
  }
  if (truncPrefixes[0].attrs.fill !== "url(#trend-trunc-hatch)") {
    throw new Error("P2-02 truncated prefix must use distinct hatch pattern");
  }
  truncPrefixes[0].dispatch("mouseenter");
  const hoverTxt = elements["trend-hover-readout"].textContent;
  if (!hoverTxt.includes("较早区间未展示")) {
    throw new Error("P2-02 truncated hover text mismatch: " + hoverTxt);
  }
  // Dense mode must keep SVG direct children far below 10,025 and preserve gap markers
  if (svg.children.length >= 4000) {
    throw new Error("Dense SVG node count too high: " + svg.children.length);
  }
  const denseGapMarkers = [...byKind("gap-marker"), ...byKind("gap-tick")];
  if (denseGapMarkers.length < 1) {
    throw new Error("Dense aggregation lost embedded 2s gap marker");
  }

  // Non-truncated 2000-segment sample: subtitle says "共 2000 段" and no truncated-prefix
  historyMode = "full_2000";
  trendChips[3].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const fullSub = elements["trend-subtitle"].textContent;
  if (!fullSub.includes("共 2000 段")) {
    throw new Error("Non-truncated 2000 subtitle mismatch: " + fullSub);
  }
  if (byKind("truncated-prefix").length !== 0) {
    throw new Error("Non-truncated 2000 sample must not render truncated-prefix");
  }

  process.stdout.write("P2_DOM_OK");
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
    assert proc.returncode == 0, f"Node P2 harness failed: {proc.stderr}"
    assert proc.stdout.strip() == "P2_DOM_OK"


def test_t2_relay_drawer_and_pairing_contract() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    for elem_id in (
        "relay-open-btn",
        "relay-nav-badge",
        "relay-modal",
        "relay-close-btn",
        "relay-keyring-warn",
        "relay-token-fetch-btn",
        "relay-token-copy-btn",
        "relay-token-rotate-btn",
        "relay-token-value",
        "relay-provider-list",
    ):
        assert f'id="{elem_id}"' in html
    assert ".relay-provider-card.is-circuit-open" in css
    assert "/api/v1/auth/status" in js and "/api/v1/auth/pairing-token" in js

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
    this.namespaceURI = tag === "svg"
      ? "http://www.w3.org/2000/svg"
      : "http://www.w3.org/1999/xhtml";
    this.children = [];
    this.attrs = {};
    this.dataset = {};
    this.classList = new FakeClassList();
    this.listeners = {};
    this.textContent = "";
    this.value = "";
    this.className = "";
    this.disabled = false;
    this.isConnected = true;
    this.style = {};
  }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  closest() { return null; }
  appendChild(c) { this.children.push(c); return c; }
  prepend(...cs) { this.children.unshift(...cs); }
  remove() {}
  replaceChildren(...cs) { this.children = [...cs]; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  dispatch(ev, payload = {}) {
    const e = { target: this, preventDefault() {}, stopPropagation() {}, ...payload };
    (this.listeners[ev] || []).forEach((fn) => fn(e));
  }
}

const ids = [
  "mode-badge", "sse-badge", "sse-text", "last-updated", "refresh-btn", "refresh-btn-label",
  "relay-open-btn", "relay-nav-badge", "relay-modal", "relay-close-btn", "relay-keyring-warn",
  "relay-token-fetch-btn", "relay-token-copy-btn", "relay-token-rotate-btn",
  "relay-token-value", "relay-refresh-btn", "relay-provider-list",
  "toast-bar", "health-grid", "health-toggle-btn", "health-summary-pill",
  "market-ticker", "runtime-input", "runtime-slider",
  "runtime-slider-readout", "gpu-filter", "gpu-model-list", "gpu-quick-chips",
  "active-filters", "count-filter", "max-cost-filter", "section-filter",
  "apply-filter-btn", "reset-filter-btn", "kpi-live", "kpi-good-deals", "kpi-lowest",
  "kpi-unranked", "kpi-reference", "kpi-intents", "live-count-badge", "live-subtitle",
  "live-tbody", "unranked-section", "unranked-count-badge", "unranked-tbody",
  "ref-section", "ref-count-badge", "ref-toggle-btn", "ref-body-wrap", "ref-tbody",
  "notify-status-hint", "notify-dnd-note", "intent-form", "intent-gpu-combobox", "intent-gpu",
  "intent-gpu-toggle", "intent-gpu-dropdown", "intent-count", "intent-runtime",
  "intent-budget", "intent-vram", "intent-error", "intent-list",
  "clear-events-btn", "event-log", "compare-dock", "compare-count", "compare-chips",
  "compare-clear-btn", "compare-open-btn", "compare-drawer", "compare-drawer-sub",
  "compare-close-btn", "compare-body", "cmd-modal", "cmd-input", "cmd-close-btn", "cmd-results",
  "trend-modal", "trend-title", "trend-subtitle", "trend-windows", "trend-close-btn",
  "trend-summary", "trend-reasons", "trend-hover-readout", "trend-svg", "trend-note",
  "trend-window-range", "trend-tbody"
];
const elements = Object.fromEntries(
  ids.map((id) => [id, new FakeElement(id === "trend-svg" ? "svg" : "div", id)])
);
elements["runtime-input"].value = "120";
elements["section-filter"].value = "all";
elements["relay-modal"].classList.add("hidden");
elements["relay-keyring-warn"].classList.add("hidden");
elements["trend-modal"].classList.add("hidden");

const storage = new Map();
const localStorage = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, String(v)),
};
let copiedText = "";
const navigator = { clipboard: { writeText: async (t) => { copiedText = t; } } };

const docListeners = {};
const document = {
  hidden: false,
  documentElement: new FakeElement("html"),
  getElementById: (id) => elements[id] || null,
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  querySelectorAll: () => [],
  addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
};

class FakeEventSource {
  constructor() {}
  addEventListener() {}
  close() {}
}

let revokedUrl = null;
let relayStatus = {
  enabled: true,
  keyring_available: true,
  providers: [
    {
      provider: "autodl", display_name: "AutoDL", account_alias: "relay-default",
      console_url: "https://www.autodl.com/market/list",
      allowed_hosts: ["autodl.com", "www.autodl.com"],
      adapter_mounted: true, configured: true, status: "circuit_open", health_status: "red",
      synced_at: "2026-12-27T04:00:00Z", cookie_count: 2, header_names: ["authorization"],
      min_interval_seconds: 60, last_error_reason: "captcha",
      last_error_at: "2026-12-27T04:05:00Z",
    },
    {
      provider: "gpushare", display_name: "恒源云", account_alias: "relay-default",
      console_url: "https://gpushare.com/store",
      allowed_hosts: ["gpushare.com", "www.gpushare.com"],
      adapter_mounted: false, configured: false, status: "unconfigured", health_status: "gray",
      synced_at: null, cookie_count: 0, header_names: [],
      min_interval_seconds: 60, last_error_reason: null, last_error_at: null,
    },
  ],
};

async function fetch(url, opts = {}) {
  if (url === "/api/v1/auth/status") {
    return { ok: true, status: 200, json: async () => relayStatus };
  }
  if (url === "/api/v1/auth/pairing-token") {
    const body = JSON.parse(opts.body || "{}");
    const tok = body.rotate ? "tok-rotated-2" : "tok-initial-1";
    return { ok: true, status: 200, json: async () => ({ token: tok, rotated: !!body.rotate }) };
  }
  if (url.startsWith("/api/v1/auth/sync/") && opts.method === "DELETE") {
    revokedUrl = url;
    relayStatus.providers[0] = {
      ...relayStatus.providers[0],
      configured: false, status: "unconfigured", health_status: "gray",
      last_error_reason: null, cookie_count: 0, header_names: [],
    };
    return { ok: true, status: 200, json: async () => ({ revoked: true }) };
  }
  if (url === "/api/v1/health") {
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
    return {
      ok: true, status: 200,
      json: async () => ({ runtime_minutes: 120, live: [], unranked: [], reference: [] }),
    };
  }
  if (url.startsWith("/api/v1/intents")) {
    return { ok: true, status: 200, json: async () => [] };
  }
  throw new Error("Unexpected URL: " + url);
}

const sandbox = {
  document, localStorage, navigator,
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

  // 1. Circuit-open badge shows alert on topbar
  if (elements["relay-nav-badge"].textContent !== "!1") {
    throw new Error("Expected !1 badge, got: " + elements["relay-nav-badge"].textContent);
  }
  if (!elements["relay-nav-badge"].className.includes("is-alert")) {
    throw new Error("Expected is-alert class on nav badge");
  }

  // 2. Open drawer -> shows circuit-open guidance & masks token initially
  elements["relay-open-btn"].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (elements["relay-modal"].classList.contains("hidden")) {
    throw new Error("Relay drawer did not open");
  }
  if (elements["relay-token-value"].textContent.includes("tok-")) {
    throw new Error("Token must stay masked until explicitly fetched");
  }
  const drawerText = collectText(elements["relay-provider-list"]).join("|");
  if (!drawerText.includes("AutoDL") || !drawerText.includes("触发人机验证")) {
    throw new Error("Missing circuit-open callout: " + drawerText);
  }

  // 3. Fetch, copy, and rotate pairing token (never stored in localStorage)
  elements["relay-token-fetch-btn"].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (elements["relay-token-value"].textContent !== "tok-initial-1") {
    throw new Error("Pairing token not displayed");
  }
  elements["relay-token-copy-btn"].dispatch("click");
  await new Promise((r) => setTimeout(r, 10));
  if (copiedText !== "tok-initial-1") throw new Error("Copy failed: " + copiedText);
  elements["relay-token-rotate-btn"].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (elements["relay-token-value"].textContent !== "tok-rotated-2") {
    throw new Error("Rotated token not displayed");
  }
  for (const v of storage.values()) {
    if (String(v).includes("tok-")) throw new Error("Pairing token must never enter localStorage");
  }

  // 4. Revoke autodl credentials -> DELETE called & nav badge cleared
  const revokeBtns = findNodes(
    elements["relay-provider-list"],
    (n) => n.tagName === "BUTTON" && n.textContent === "撤销凭据"
  );
  if (revokeBtns.length !== 1) throw new Error("Expected 1 revoke button");
  revokeBtns[0].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  if (revokedUrl !== "/api/v1/auth/sync/autodl?account_alias=relay-default") {
    throw new Error("Unexpected revoke URL: " + revokedUrl);
  }
  if (!elements["relay-nav-badge"].className.includes("hidden")) {
    throw new Error("Badge should hide after all providers revoked");
  }

  // 5. Closing drawer wipes token from DOM
  docListeners["keydown"][0]({ key: "Escape", preventDefault() {} });
  if (!elements["relay-modal"].classList.contains("hidden")) {
    throw new Error("Escape did not close relay drawer");
  }
  if (elements["relay-token-value"].textContent.includes("tok-")) {
    throw new Error("Token leaked in DOM after closing drawer");
  }

  process.stdout.write("T2_RELAY_DOM_OK");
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
    assert proc.returncode == 0, f"Node T2 relay harness failed: {proc.stderr}"
    assert proc.stdout.strip() == "T2_RELAY_DOM_OK"


def test_r3_p1_09_to_12_and_relay_drawer_states() -> None:
    """R3 regression: real toast-bar, zero stale prices, theme after disconnect, batch seq."""
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")

    # P1-09: toast-bar must genuinely exist in index.html & styles.css
    assert 'id="toast-bar"' in html
    assert ".toast-bar" in css and ".toast-err" in css
    assert "tableRenderSeq" in js
    assert "state.trend.renderedData = degraded" in js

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
    this.namespaceURI = tag === "svg"
      ? "http://www.w3.org/2000/svg"
      : "http://www.w3.org/1999/xhtml";
    this.children = [];
    this.parentNode = null;
    this.attrs = {};
    this.dataset = {};
    this.classList = new FakeClassList();
    this.listeners = {};
    this.textContent = "";
    this.value = "";
    this.className = "";
    this.title = "";
    this.checked = false;
    this.disabled = false;
    this.open = false;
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
}

const htmlSource = fs.readFileSync(process.argv[2], "utf8");
const realHtmlIds = new Set();
for (const m of htmlSource.matchAll(/\bid="([^"]+)"/g)) realHtmlIds.add(m[1]);

const ids = [
  "mode-badge", "sse-badge", "sse-text", "last-updated", "refresh-btn", "refresh-btn-label",
  "theme-toggle-btn", "theme-icon-sun", "theme-icon-moon", "toast-bar",
  "relay-open-btn", "relay-nav-badge", "relay-modal", "relay-close-btn", "relay-keyring-warn",
  "relay-token-fetch-btn", "relay-token-copy-btn", "relay-token-rotate-btn",
  "relay-token-value", "relay-refresh-btn", "relay-provider-list", "relay-provider-count",
  "health-grid", "health-toggle-btn", "health-summary-pill", "market-ticker",
  "runtime-input", "runtime-slider", "runtime-slider-readout", "gpu-combobox", "gpu-filter",
  "gpu-dropdown-toggle", "gpu-dropdown", "gpu-model-list", "gpu-quick-chips",
  "active-filters", "count-filter", "max-cost-filter",
  "section-filter", "apply-filter-btn", "reset-filter-btn", "kpi-live", "kpi-good-deals",
  "kpi-lowest", "kpi-unranked", "kpi-reference", "kpi-intents", "live-count-badge",
  "live-subtitle", "live-tbody", "unranked-section", "unranked-count-badge", "unranked-tbody",
  "ref-section", "ref-count-badge", "ref-toggle-btn", "ref-body-wrap", "ref-tbody",
  "notify-status-hint", "notify-dnd-note", "intent-form", "intent-gpu-combobox", "intent-gpu",
  "intent-gpu-toggle", "intent-gpu-dropdown", "intent-count", "intent-runtime",
  "intent-budget", "intent-vram", "intent-error", "intent-list",
  "clear-events-btn", "event-log", "compare-dock", "compare-count", "compare-chips",
  "compare-clear-btn", "compare-open-btn", "compare-drawer", "compare-drawer-sub",
  "compare-close-btn", "compare-body", "cmd-modal", "cmd-input", "cmd-close-btn", "cmd-results",
  "trend-modal", "trend-title", "trend-subtitle", "trend-windows", "trend-close-btn",
  "trend-summary", "trend-reasons", "trend-hover-readout", "trend-svg", "trend-note",
  "trend-window-range", "trend-tbody"
];
for (const id of ids) {
  if (!realHtmlIds.has(id)) {
    throw new Error("Harness ID missing in real index.html: " + id);
  }
}

const elements = Object.fromEntries(
  ids.map((id) => [id, new FakeElement(id === "trend-svg" ? "svg" : "div", id)])
);
elements["runtime-input"].value = "120";
elements["section-filter"].value = "all";
elements["trend-modal"].classList.add("hidden");
elements["compare-dock"].classList.add("hidden");
elements["compare-drawer"].classList.add("hidden");
elements["relay-modal"].classList.add("hidden");
elements["cmd-modal"].classList.add("hidden");

const docEl = new FakeElement("html");
const docListeners = {};
const sortBtns = ["vram", "cost"].map((k) => {
  const b = new FakeElement("button");
  b.dataset.sortKey = k;
  return b;
});
const trendChips = [24, 72, 168, 720].map((h) => {
  const c = new FakeElement("button");
  c.dataset.hours = String(h);
  return c;
});
const document = {
  hidden: false,
  documentElement: docEl,
  getElementById: (id) => elements[id] || null,
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  querySelectorAll: (sel) => {
    if (sel === ".sort-btn") return sortBtns;
    if (sel === "#trend-windows .chip") return trendChips;
    return [];
  },
  addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
};

let sseInstance = null;
class FakeEventSource {
  constructor() { sseInstance = this; }
  addEventListener() {}
  close() {}
}

function makeOffer(i, cost) {
  return {
    source: "a".repeat(64), offer_id: "o-" + i, config_hash: "cfg-" + i,
    provider: i % 2 === 0 ? "gpuhome" : "aigalaxy", product: "p", region: "华东",
    gpu_model_norm: i % 2 === 0 ? "RTX 4090" : "A100", gpu_count: 1,
    vram_gb: i % 2 === 0 ? 24 : 40, raw_price: "1.50", currency: "CNY",
    billing_type: "on_demand", price_basis: "per_gpu", billing_granularity: 1,
    effective_task_cost: String(cost), billed_minutes: 120, estimate_status: "exact",
    access_mode: "PUBLIC", stock_level: "S3", price_level: "P2",
    availability: "available", available_count: 2, count_unit: "gpu",
    ranked: true, evidence_live: true, reasons: [], version: 1,
    fetched_at: "2026-12-30T00:00:00Z", stock_expires_at: "2099-01-01T00:00:00Z",
    price_expires_at: "2099-01-01T00:00:00Z", expires_at: "2099-01-01T00:00:00Z",
    deal: {
      is_good_deal: true, badge_eligible: true, current_price: "1.500000",
      p20: "1.600000", weighted_mean: "1.800000", query_coverage: "0.95",
      price_coverage: "0.95", priced_seconds: 100000, reasons: [],
    },
  };
}

const hundredOffers = Array.from(
  { length: 100 },
  (_, i) => makeOffer(i, (1 + i * 0.01).toFixed(2))
);
let currentOffersResp = { runtime_minutes: 120, live: hundredOffers, unranked: [], reference: [] };

const relayStatusResp = {
  enabled: true,
  keyring_available: true,
  providers: [
    {
      provider: "autodl", display_name: "AutoDL", account_alias: "relay-default",
      console_url: "https://www.autodl.com/market/list", allowed_hosts: ["www.autodl.com"],
      adapter_mounted: true, configured: false, status: "revoke_pending", cleanup_pending: true,
      health_status: "gray", synced_at: null, cookie_count: 0, header_names: [],
      min_interval_seconds: 60, last_error_reason: null, last_error_at: null,
    },
    {
      provider: "gpushare", display_name: "恒源云", account_alias: "relay-default",
      console_url: "https://gpushare.com/store", allowed_hosts: ["gpushare.com"],
      adapter_mounted: true, configured: true, status: "synced_standby", cleanup_pending: false,
      health_status: "red", synced_at: "2026-12-30T00:00:00Z", cookie_count: 1,
      header_names: ["authorization"], min_interval_seconds: 60,
      last_error_reason: "schema", last_error_at: "2026-12-30T00:05:00Z",
    },
  ],
};

async function fetch(url) {
  if (url === "/api/v1/health") {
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
  if (url === "/api/v1/auth/status") {
    return { ok: true, status: 200, json: async () => relayStatusResp };
  }
  if (url.startsWith("/api/v1/offers")) {
    return { ok: true, status: 200, json: async () => currentOffersResp };
  }
  if (url.startsWith("/api/v1/intents")) {
    return { ok: true, status: 200, json: async () => [] };
  }
  if (url.startsWith("/api/v1/history")) {
    return {
      ok: true, status: 200,
      json: async () => ({
        source: "a".repeat(64), config_hash: "cfg-0",
        window_start: "2026-12-23T00:00:00Z", window_end: "2026-12-30T00:00:00Z",
        window_hours: 168, price_unit: "cny_per_hour", truncated: false,
        deal: {
          is_good_deal: true, current_price: "1.500000", weighted_mean: "1.800000",
          p20: "1.600000", query_coverage: "0.95", price_coverage: "0.95",
          priced_seconds: 100000, window_hours: 168, reasons: [],
        },
        intervals: [{
          start: "2026-12-29T00:00:00Z", end: "2026-12-30T00:00:00Z",
          availability: "available", price: "1.500000",
        }],
      }),
    };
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
  // Immediately re-sort while initial 100-row batched render has second chunk (20 rows) pending!
  await new Promise((r) => setTimeout(r, 0));
  sortBtns[0].dispatch("click");
  await new Promise((r) => setTimeout(r, 30));

  // P1-12: live-tbody must have strictly 100 rows (never 120 mixed rows)
  if (elements["live-tbody"].children.length !== 100) {
    throw new Error("P1-12 batch mixing bug: expected 100 rows, got " +
      elements["live-tbody"].children.length);
  }

  // P1-09: invalid count triggers visible toast in real toast-bar
  elements["count-filter"].value = "abc";
  elements["apply-filter-btn"].dispatch("click");
  const toastText = collectText(elements["toast-bar"]).join("|");
  if (!toastText.includes("卡数须为")) {
    throw new Error("P1-09 toast missing on invalid filter: " + toastText);
  }
  elements["count-filter"].value = "";

  // Custom GPU combobox: click/toggle opens & closes cleanly, caret toggles is-open
  elements["gpu-dropdown"].classList.add("hidden");
  elements["gpu-dropdown-toggle"].dispatch("click");
  if (
    elements["gpu-dropdown"].classList.contains("hidden") ||
    !elements["gpu-combobox"].classList.contains("is-open")
  ) {
    throw new Error("GPU dropdown toggle did not open menu");
  }
  elements["gpu-dropdown-toggle"].dispatch("click");
  if (
    !elements["gpu-dropdown"].classList.contains("hidden") ||
    elements["gpu-combobox"].classList.contains("is-open")
  ) {
    throw new Error("Second click on GPU dropdown toggle did not close menu");
  }
  elements["gpu-filter"].dispatch("click");
  if (elements["gpu-dropdown"].classList.contains("hidden")) {
    throw new Error("Click on GPU input did not open menu");
  }
  elements["gpu-filter"].dispatch("click");
  if (!elements["gpu-dropdown"].classList.contains("hidden")) {
    throw new Error("Second click on GPU input did not close menu");
  }
  elements["intent-gpu-dropdown"].classList.add("hidden");
  elements["intent-gpu-toggle"].dispatch("click");
  if (
    elements["intent-gpu-dropdown"].classList.contains("hidden") ||
    !elements["intent-gpu-combobox"].classList.contains("is-open")
  ) {
    throw new Error("Intent GPU dropdown toggle did not open menu");
  }
  elements["intent-gpu-toggle"].dispatch("click");
  if (
    !elements["intent-gpu-dropdown"].classList.contains("hidden") ||
    elements["intent-gpu-combobox"].classList.contains("is-open")
  ) {
    throw new Error("Second click on intent GPU toggle did not close menu");
  }

  // P1-03 + P1-05: relay drawer shows retry cleanup for revoke_pending & red alert for active+red
  elements["relay-open-btn"].dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  const relayText = collectText(elements["relay-provider-list"]).join("|");
  if (!relayText.includes("重试清除凭据") || !relayText.includes("监控异常")) {
    throw new Error("P1-03/05 relay drawer states missing: " + relayText);
  }
  elements["relay-close-btn"].dispatch("click");

  // P1-10 + P1-11: open trend + select 2 compare rows, then trigger SSE disconnect + theme switch
  elements["live-tbody"].children[0].dispatch("click");
  elements["live-tbody"].children[2].dispatch("click");
  const checks = findNodes(
    elements["live-tbody"],
    (n) => n.tagName === "INPUT" && n.className === "row-check"
  );
  checks[0].checked = true; checks[0].dispatch("change");
  checks[1].checked = true; checks[1].dispatch("change");
  if (elements["compare-dock"].classList.contains("hidden")) {
    throw new Error("Compare dock should be visible before disconnect");
  }
  const trendBtn = findNodes(
    elements["live-tbody"],
    (n) => n.tagName === "BUTTON" && n.textContent === "价格趋势"
  )[0];
  trendBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));

  // Trigger SSE disconnect -> withdraws ticker, compare dock, and trend live price
  sseInstance.onerror();
  const tickerAfter = collectText(elements["market-ticker"]).join("|");
  if (tickerAfter.includes("RTX 4090") || tickerAfter.includes("A100")) {
    throw new Error("P1-10 stale ticker survived disconnect: " + tickerAfter);
  }
  if (!elements["compare-dock"].classList.contains("hidden")) {
    throw new Error("P1-10 stale compare dock survived disconnect");
  }

  // P1-11: switch theme after disconnect must NOT resurrect current price dot in SVG
  elements["theme-toggle-btn"].dispatch("click");
  const svgTitlesAfterTheme = findNodes(
    elements["trend-svg"],
    (n) => n.tagName === "TITLE"
  ).map((n) => n.textContent).join("|");
  if (svgTitlesAfterTheme.includes("当前规范价")) {
    throw new Error("P1-11 theme switch resurrected stale current price: " + svgTitlesAfterTheme);
  }

  process.stdout.write("R3_FRONTEND_OK");
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(  # noqa: S603
        [node, "-e", harness, str(STATIC_DIR / "app.js"), str(STATIC_DIR / "index.html")],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node R3 frontend harness failed: {proc.stderr}"
    assert proc.stdout.strip() == "R3_FRONTEND_OK"

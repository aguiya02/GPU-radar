"use strict";

(() => {
  const PROVIDER_NAMES = {
    matpool: "矩池云",
    compshare: "优云智算",
    aliyun: "阿里云 ECS",
    tencent: "腾讯云 CVM",
    autodl: "AutoDL",
    gpuhome: "智川云",
    aigalaxy: "智星云",
    xiangongyun: "仙宫云",
    mock: "Mock 演练源",
  };

  const REASON_LABELS = {
    access_mode: "非公开/只读授权",
    availability: "当前缺货/状态未知",
    stock_level: "库存证据不足 (非 S2+)",
    price: "价格非实价 (P0/P1 或缺价)",
    future_snapshot: "快照时间异常",
    snapshot_expired: "快照已过期",
    stock_expired_or_unknown: "库存有效期已过",
    price_expired_or_unknown: "价格有效期已过",
    gpu_count: "卡数不匹配",
    config_hash: "配置不匹配",
    insufficient_stock: "余量不足",
    missing_count_unit: "库存数量缺少单位",
    invalid_s4_count: "S4 证据非法携带数量",
    same_host: "非同机多卡",
    query_unknown: "最近一次抓取失败(未知)",
  };

  const MAX_KNOWN_MODELS = 200;
  const RENDER_BATCH_SIZE = 80;

  const NOTIFY_REASON_LABELS = {
    missing_wechat_credentials: "未配齐微信凭据",
    unsupported_platform: "当前系统不支持桌面弹窗",
    disabled: "未启用",
  };

  const MISSING_LABELS = {
    disk_cost: "磁盘费未知",
    network_cost: "流量费未知",
    image_cost: "镜像费未知",
    one_off_cost: "一次性费未知",
    raw_price: "单价未知",
    package_terms: "套餐条款缺失",
    package_price: "套餐价未知",
    valid_time_window: "限时窗口未核实",
    overage_rule: "超时费规则未知",
    currency: "非 CNY 币种",
    amount_range: "总价超出可表示范围",
  };

  const STATUS_META = {
    green: { label: "绿灯 · 正常", cls: "pill-ok" },
    yellow: { label: "黄灯 · 退避/过期", cls: "pill-warn" },
    red: { label: "红灯 · 暂停", cls: "pill-bad" },
    gray: { label: "灰灯 · 未就绪", cls: "pill-muted" },
  };

  const DEAL_REASON_LABELS = {
    low_query_coverage: "查询覆盖率 < 80%",
    no_available_time: "窗口内无确认有货时段",
    low_price_coverage: "价格覆盖率 < 80%",
    insufficient_priced_duration: "有效有货累计 < 6 小时",
    no_valid_price: "暂无有效历史价格",
    constant_price: "窗口内恒定价格（不标好价）",
    missing_current_price: "当前无有效实价",
    above_p20: "当前价高于 P20 门槛",
  };

  const state = {
    runtimeMinutes: 120,
    gpuModel: "",
    gpuCount: "",
    maxCost: "",
    section: "all",
    refExpanded: false,
    lastRefCount: 0,
    knownModels: new Set(),
    eventSource: null,
    refreshTimer: null,
    expiryTimer: null,
    trend: {
      open: false,
      source: "",
      configHash: "",
      title: "",
      windowHours: 168,
      ranked: false,
      bucket: "reference",
      renderedKey: "",
      renderedData: null,
      renderedAt: "",
    },
    generation: { offers: 0, health: 0, intents: 0, history: 0 },
  };

  const el = (id) => document.getElementById(id);

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  }

  function safeHttpsUrl(raw) {
    if (typeof raw !== "string") return null;
    try {
      const parsed = new URL(raw);
      return parsed.protocol === "https:" ? parsed.toString() : null;
    } catch {
      return null;
    }
  }

  function formatYuan(value, currency = "CNY") {
    if (value === null || value === undefined || value === "") return "未知";
    const raw = String(value);
    const prefix = currency === "CNY" ? "¥" : currency + " ";
    const match = /^(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(raw);
    if (!match) return "未知";
    const exponent = Number(match[3] || 0);
    if (Math.abs(exponent) > 60) return prefix + raw;
    const digits = match[1] + (match[2] || "");
    const point = match[1].length + exponent;
    const whole = point <= 0 ? "0" : digits.padEnd(point, "0").slice(0, point);
    const fraction = ("0".repeat(Math.max(0, -point)) + digits.slice(Math.max(0, point))).replace(/0+$/, "");
    const places = Math.max(6, fraction.search(/[1-9]/) + 1);
    return prefix + whole + "." + fraction.padEnd(2, "0").slice(0, places) + (fraction.length > places ? "…" : "");
  }

  function unitPrice(offer) {
    if (offer.price_basis === "package") {
      const terms = offer.package_terms;
      return formatYuan(terms?.package_price, offer.currency) + "/套餐" +
        (terms?.package_duration ? " (" + terms.package_duration + " 分钟)" : "");
    }
    const suffix = offer.billing_type === "unknown" ? "（周期未核实）" :
      offer.price_basis === "per_machine" ? "/台时" : "/卡时";
    return formatYuan(offer.raw_price, offer.currency) + suffix;
  }

  function positiveInt(value, limit) {
    if (!/^[0-9]+$/.test(value)) return null;
    const number = Number(value);
    return Number.isSafeInteger(number) && number > 0 && number <= limit ? number : null;
  }

  function expiry(offer) {
    const limits = [offer.stock_expires_at, offer.price_expires_at];
    if (offer.expires_at != null) limits.push(offer.expires_at);
    return Math.min(...limits.map(value => Date.parse(value)));
  }

  function formatLocalTime(iso) {
    if (!iso) return "-";
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return String(iso);
    return date.toLocaleTimeString("zh-CN", { hour12: false });
  }

  function formatRemaining(iso) {
    if (!iso) return "有效期未知";
    const ms = new Date(iso).getTime() - Date.now();
    if (Number.isNaN(ms)) return "-";
    if (ms <= 0) return "已过期";
    const sec = Math.ceil(ms / 1000);
    return sec >= 60 ? `余 ${Math.floor(sec / 60)}m${sec % 60}s` : `余 ${sec}s`;
  }

  function formatPercent(raw) {
    if (raw === null || raw === undefined || raw === "") return "-";
    const str = String(raw).trim();
    const match = /^(\d+)(?:\.(\d+))?$/.exec(str);
    if (!match) return "-";
    const whole = match[1];
    const frac = match[2] || "";
    const shiftedWhole = (whole + frac.padEnd(2, "0").slice(0, 2)).replace(/^0+(?=\d)/, "");
    const rest = frac.slice(2).replace(/0+$/, "");
    if (!rest) return `${shiftedWhole}%`;
    return `${shiftedWhole}.${rest.slice(0, 2)}%`;
  }

  function formatDurationSeconds(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "-";
    const total = Math.floor(seconds);
    if (total < 60) return `${total}秒`;
    if (total < 3600) {
      const m = Math.floor(total / 60);
      const s = total % 60;
      return s > 0 && m < 10 ? `${m}分${s}秒` : `${m}分钟`;
    }
    const h = total / 3600;
    const text = Number.isInteger(h) ? String(h) : h.toFixed(1).replace(/\.0$/, "");
    return `${text}小时`;
  }

  function formatDateTime(iso, short = false) {
    if (!iso) return "-";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const pad = (n) => String(n).padStart(2, "0");
    const md = `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if (short) return `${md} ${hm}`;
    return `${md} ${hm}:${pad(d.getSeconds())}`;
  }

  function formatAxisTick(ms, windowHours) {
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "";
    const pad = (n) => String(n).padStart(2, "0");
    if (windowHours <= 24) return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:00`;
  }

  function formatYAxisYuan(value) {
    if (!Number.isFinite(value)) return "";
    const fixed = value >= 100 ? value.toFixed(1) : value >= 10 ? value.toFixed(2) : value.toFixed(3);
    return "¥" + fixed.replace(/(\.\d*?[1-9])0+$/, "$1").replace(/\.0+$/, ".00");
  }

  function priceUnitLabel(unit) {
    return unit === "cny_per_package" ? "元/套餐" : "元/小时";
  }

  function offerDisplayTitle(offer) {
    const provider = PROVIDER_NAMES[offer.provider] || offer.provider;
    return `${provider} · ${offer.region} · ${offer.gpu_model_norm} × ${offer.gpu_count}`;
  }

  function showToast(text, kind = "info") {
    const bar = el("toast-bar");
    const toast = node("div", `toast ${kind === "hit" ? "toast-hit" : kind === "err" ? "toast-err" : ""}`);
    toast.appendChild(node("span", "", text));
    const closeBtn = node("button", "btn btn-ghost btn-xs", "关闭");
    closeBtn.type = "button";
    closeBtn.addEventListener("click", () => toast.remove());
    toast.appendChild(closeBtn);
    bar.prepend(toast);
    while (bar.children.length > 4) {
      bar.lastElementChild.remove();
    }
    window.setTimeout(() => {
      if (toast.isConnected) toast.remove();
    }, 8000);
  }

  async function apiJson(path, options = {}) {
    const resp = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    if (resp.status === 204) return null;
    let payload = null;
    try {
      payload = await resp.json();
    } catch {
      payload = null;
    }
    if (!resp.ok) {
      const detail = payload && typeof payload.detail === "string" ? payload.detail : `HTTP ${resp.status}`;
      throw new Error(detail);
    }
    return payload;
  }

  function updateDatalist() {
    const list = el("gpu-model-list");
    list.replaceChildren();
    Array.from(state.knownModels)
      .sort((a, b) => a.localeCompare(b))
      .forEach((model) => {
        const option = document.createElement("option");
        option.value = model;
        list.appendChild(option);
      });
  }

  function renderNotificationHint(notifications) {
    const hint = el("notify-status-hint");
    if (!hint) return;
    if (!notifications || typeof notifications !== "object") {
      hint.textContent = "通知状态未知";
      return;
    }
    const desktop = notifications.desktop || {};
    const wechat = notifications.wechat || {};
    if (desktop.enabled && wechat.enabled) {
      hint.textContent = "桌面 + 微信双通道就绪";
    } else if (wechat.enabled) {
      const reason = NOTIFY_REASON_LABELS[desktop.reason] || "桌面已关闭";
      hint.textContent = `仅微信通道就绪（${reason}）`;
    } else if (desktop.enabled) {
      hint.textContent = "仅桌面通道就绪";
    } else {
      const reason = NOTIFY_REASON_LABELS[wechat.reason] || "未配置通知通道";
      hint.textContent = `通知已关闭（${reason}）`;
    }
  }

  function renderHealth(data) {
    renderNotificationHint(data.notifications);
    const modeBadge = el("mode-badge");
    const modeText = data.mock ? `${data.mode} · Mock 演练` : `${data.mode} · 实机只读`;
    modeBadge.textContent = modeText;
    modeBadge.className = `pill ${data.mock ? "pill-muted" : "pill-live"}`;

    const grid = el("health-grid");
    grid.replaceChildren();
    const providers = Array.isArray(data.providers) ? data.providers : [];
    if (!providers.length) {
      grid.appendChild(node("div", "empty-inline", "当前未注册任何平台适配器"));
      return;
    }

    providers.forEach((item) => {
      const meta = STATUS_META[item.status] || STATUS_META.gray;
      const card = node("div", "health-card");

      const top = node("div", "health-top");
      const title = `${item.product} · ${item.region}`;
      top.appendChild(node("span", "health-name", title));
      const badge = node("span", `pill ${meta.cls}`);
      badge.appendChild(node("span", "dot"));
      badge.appendChild(document.createTextNode(meta.label));
      top.appendChild(badge);
      card.appendChild(top);

      const rate =
        item.success_rate_24h !== null && item.success_rate_24h !== undefined
          ? `${(Number(item.success_rate_24h) * 100).toFixed(1)}%`
          : "-";
      const latency = item.latency_p95 !== null && item.latency_p95 !== undefined ? `${item.latency_p95}ms` : "-";
      const age = item.data_age_seconds !== null && item.data_age_seconds !== undefined ? `${item.data_age_seconds}s` : "-";

      const metrics = node("div", "health-metrics num");
      metrics.appendChild(node("span", "", `24h成功率 ${rate}`));
      metrics.appendChild(node("span", "", `P95 ${latency}`));
      metrics.appendChild(node("span", "", `数据龄 ${age}`));
      metrics.appendChild(node("span", "", `连败 ${item.consecutive_failures}`));
      card.appendChild(metrics);

      const sub = node("div", "cell-sub", `端点 ${item.endpoint} · 鉴权 ${item.auth_status}`);
      card.appendChild(sub);
      grid.appendChild(card);
    });
  }

  function buildSpecCell(offer) {
    const td = document.createElement("td");
    td.appendChild(node("div", "cell-main", `${offer.gpu_model_norm} × ${offer.gpu_count}`));
    const parts = [];
    if (offer.vram_gb) parts.push(`${offer.vram_gb}GB 显存`);
    if (offer.driver) parts.push(`驱动 ${offer.driver}`);
    if (offer.available_count !== null && offer.available_count !== undefined) {
      parts.push(`余 ${offer.available_count} ${offer.count_unit || ""}`.trim());
    }
    if (offer.same_host === true && offer.gpu_count > 1) parts.push("同机");
    td.appendChild(node("div", "cell-sub", parts.join(" · ") || "基础规格"));
    return td;
  }

  function buildProviderCell(offer) {
    const td = document.createElement("td");
    const label = PROVIDER_NAMES[offer.provider] || offer.provider;
    td.appendChild(node("div", "cell-main", `${label} · ${offer.region}`));
    const deadline = expiry(offer);
    const meta = [offer.product, `v${offer.version}`, formatRemaining(Number.isFinite(deadline) ? deadline : null)].join(" · ");
    td.appendChild(node("div", "cell-sub num", meta));
    return td;
  }

  function buildEvidenceCell(offer) {
    const td = document.createElement("td");
    const row = node("div", "tag-row");
    row.appendChild(node("span", "tag", offer.access_mode));
    row.appendChild(node("span", `tag ${["S2", "S3", "S4"].includes(offer.stock_level) ? "tag-ok" : "tag-warn"}`, offer.stock_level));
    row.appendChild(node("span", `tag ${["P2", "P3"].includes(offer.price_level) ? "tag-ok" : "tag-warn"}`, offer.price_level));
    td.appendChild(row);
    const availText =
      offer.availability === "available"
        ? "确认有货"
        : offer.availability === "unavailable"
          ? "暂无余量"
          : "状态未知";
    td.appendChild(node("div", "cell-sub", availText));
    return td;
  }

  function buildDealMeta(...parts) {
    const meta = node("div", "deal-meta num");
    parts.filter(Boolean).forEach((text) => {
      meta.appendChild(node("span", "deal-meta-part", text));
    });
    return meta;
  }

  function buildDealInline(offer, allowGoodBadge) {
    const deal = offer.deal;
    if (!deal || typeof deal !== "object") return null;
    const box = node("div", "deal-inline");
    const reasons = Array.isArray(deal.reasons) ? deal.reasons : [];
    const badgeAllowed = Boolean(
      allowGoodBadge &&
        offer.ranked === true &&
        offer.evidence_live !== false &&
        deal.badge_eligible !== false
    );

    if (badgeAllowed && deal.is_good_deal) {
      box.appendChild(node("span", "deal-badge deal-badge-good", "近 7 天好价"));
      box.appendChild(
        buildDealMeta(`≤ P20 ${formatYuan(deal.p20)}`, `均价 ${formatYuan(deal.weighted_mean)}`)
      );
      return box;
    }

    if (badgeAllowed && reasons.length === 1 && reasons[0] === "constant_price") {
      box.appendChild(node("span", "deal-badge deal-badge-neutral", "7 天恒价"));
      box.appendChild(
        buildDealMeta(`均价 ${formatYuan(deal.weighted_mean)}`, `覆盖 ${formatPercent(deal.query_coverage)}`)
      );
      return box;
    }

    if (badgeAllowed && reasons.length === 1 && reasons[0] === "above_p20") {
      box.appendChild(node("span", "deal-badge deal-badge-neutral", "高于 P20"));
      box.appendChild(
        buildDealMeta(`P20 ${formatYuan(deal.p20)}`, `均价 ${formatYuan(deal.weighted_mean)}`)
      );
      return box;
    }

    if (deal.weighted_mean !== null && deal.weighted_mean !== undefined) {
      box.appendChild(
        node("span", "deal-badge deal-badge-muted", badgeAllowed ? "样本积累中" : "基础价参考")
      );
      box.appendChild(
        buildDealMeta(`均价 ${formatYuan(deal.weighted_mean)}`, `覆盖 ${formatPercent(deal.query_coverage)}`)
      );
      return box;
    }

    box.appendChild(node("span", "deal-badge deal-badge-muted", "暂无历史"));
    box.appendChild(buildDealMeta(`覆盖 ${formatPercent(deal.query_coverage)}`));
    return box;
  }

  function buildLinkCell(offer, label = "去平台") {
    const td = document.createElement("td");
    const stack = node("div", "action-stack");
    if (offer.source && offer.config_hash) {
      const trendBtn = node("button", "trend-trigger", "价格趋势");
      trendBtn.type = "button";
      trendBtn.addEventListener("click", () => openTrend(offer));
      stack.appendChild(trendBtn);
    }
    const safeUrl = safeHttpsUrl(offer.deep_link);
    if (safeUrl) {
      const a = node("a", "link-btn", label);
      a.href = safeUrl;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      stack.appendChild(a);
    } else if (!stack.childElementCount) {
      stack.appendChild(node("span", "cell-sub", "-"));
    }
    td.appendChild(stack);
    return td;
  }

  function syncRefCollapse() {
    const detailsEl = el("ref-section");
    const btn = el("ref-toggle-btn");
    if (!detailsEl || !btn) return;
    const expanded = state.section === "reference" || state.refExpanded;
    if (detailsEl.open !== expanded) detailsEl.open = expanded;
    const label = expanded ? "收起参考区" : "展开参考区";
    btn.title = label;
    btn.setAttribute("aria-label", label);
  }

  function renderRowsBatched(tbody, items, buildRow, emptyText, colSpan, generation) {
    tbody.replaceChildren();
    if (!items.length) {
      const tr = document.createElement("tr");
      const td = node("td", "empty-cell", emptyText);
      td.colSpan = colSpan;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    let offset = 0;
    const appendChunk = () => {
      if (generation !== state.generation.offers) return;
      const end = Math.min(offset + RENDER_BATCH_SIZE, items.length);
      const container =
        typeof document.createDocumentFragment === "function"
          ? document.createDocumentFragment()
          : tbody;
      for (let idx = offset; idx < end; idx++) {
        container.appendChild(buildRow(items[idx], idx));
      }
      if (container !== tbody) tbody.appendChild(container);
      offset = end;
      if (offset < items.length) {
        window.setTimeout(appendChunk, 0);
      }
    };
    appendChunk();
  }

  function renderOffers(data) {
    window.clearTimeout(state.expiryTimer);
    const renderGen = state.generation.offers;
    const now = Date.now();
    const fresh = item => expiry(item) > now;
    const live = (data.live || []).filter(fresh);
    const unranked = (data.unranked || []).filter(fresh);
    const soonest = Math.min(...[...live, ...unranked].map(expiry));
    if (Number.isFinite(soonest)) {
      state.expiryTimer = window.setTimeout(() => {
        renderOffers(data);
        scheduleReload();
      }, Math.min(2147483647, soonest - now));
    }
    const reference = Array.isArray(data.reference) ? data.reference : [];

    if (!state.gpuModel && !state.gpuCount && !state.maxCost && state.section === "all") {
      state.knownModels = new Set();
    }
    for (const item of [...live, ...unranked, ...reference]) {
      if (state.knownModels.size >= MAX_KNOWN_MODELS) break;
      if (item.gpu_model_norm) state.knownModels.add(item.gpu_model_norm);
    }
    updateDatalist();

    el("kpi-live").textContent = String(live.length);
    const goodDealsCount = live.filter(
      (item) =>
        item.ranked === true &&
        item.evidence_live !== false &&
        item.deal &&
        item.deal.is_good_deal === true &&
        item.deal.badge_eligible !== false
    ).length;
    const goodDealsEl = el("kpi-good-deals");
    if (goodDealsEl) {
      goodDealsEl.textContent = String(goodDealsCount);
      goodDealsEl.closest(".kpi-card")?.classList.toggle("has-deals", goodDealsCount > 0);
    }
    el("kpi-unranked").textContent = String(unranked.length);
    el("kpi-reference").textContent = String(reference.length);
    el("kpi-lowest").textContent = live.length ? formatYuan(live[0].effective_task_cost) : "-";

    el("live-count-badge").textContent = String(live.length);
    el("unranked-count-badge").textContent = String(unranked.length);
    el("ref-count-badge").textContent = String(reference.length);
    state.lastRefCount = reference.length;
    syncRefCollapse();
    el("live-subtitle").textContent = `按 ${data.runtime_minutes} 分钟预计任务总花费升序 · 须满足 S2+/P2+ 且未过期`;

    const liveBody = el("live-tbody");
    renderRowsBatched(
      liveBody,
      live,
      (offer, idx) => {
        const tr = document.createElement("tr");

        const rankTd = document.createElement("td");
        rankTd.appendChild(node("span", `rank-num num ${idx === 0 ? "rank-top" : ""}`, idx + 1));
        tr.appendChild(rankTd);

        tr.appendChild(buildProviderCell(offer));
        tr.appendChild(buildSpecCell(offer));

        const hourlyTd = node("td", "align-right num");
        hourlyTd.appendChild(node("div", "cell-main price-unit-line", unitPrice(offer)));
        if (offer.billing_type === "spot") {
          hourlyTd.appendChild(node("div", "cell-sub", "抢占式 · 可能回收"));
        }
        const dealEl = buildDealInline(offer, true);
        if (dealEl) hourlyTd.appendChild(dealEl);
        tr.appendChild(hourlyTd);

        const totalTd = node("td", "align-right num");
        totalTd.appendChild(node("div", "price-hero", formatYuan(offer.effective_task_cost)));
        totalTd.appendChild(node("div", "cell-sub", `计费 ${offer.billed_minutes} 分钟`));
        tr.appendChild(totalTd);

        const billingTd = document.createElement("td");
        const billParts = [`步长 ${offer.billing_granularity}m`];
        if (offer.setup_time_estimate > 0) billParts.push(`准备 ${offer.setup_time_estimate}m`);
        billingTd.appendChild(node("div", "cell-main", billParts.join(" · ")));
        billingTd.appendChild(node("div", "cell-sub", offer.disk_note || offer.estimate_status));
        tr.appendChild(billingTd);

        tr.appendChild(buildEvidenceCell(offer));
        tr.appendChild(buildLinkCell(offer, "直达核验"));
        return tr;
      },
      "当前筛选条件下暂无符合 S2+/P2+ 准入标准的实时有货条目",
      8,
      renderGen
    );

    const unrankedSection = el("unranked-section");
    const unrankedBody = el("unranked-tbody");
    if (unranked.length) {
      unrankedSection.classList.remove("hidden");
      renderRowsBatched(
        unrankedBody,
        unranked,
        (offer) => {
          const tr = document.createElement("tr");
          tr.appendChild(buildProviderCell(offer));
          tr.appendChild(buildSpecCell(offer));
          const priceTd = node("td", "align-right num");
          priceTd.appendChild(node("div", "cell-main", unitPrice(offer)));
          const unrankedDeal = buildDealInline(offer, false);
          if (unrankedDeal) priceTd.appendChild(unrankedDeal);
          tr.appendChild(priceTd);

          const missTd = document.createElement("td");
          const tags = node("div", "tag-row");
          (offer.missing || []).forEach((m) => {
            tags.appendChild(node("span", "tag tag-warn", MISSING_LABELS[m] || m));
          });
          missTd.appendChild(tags);
          tr.appendChild(missTd);

          tr.appendChild(buildEvidenceCell(offer));
          tr.appendChild(buildLinkCell(offer, "直达核验"));
          return tr;
        },
        "",
        6,
        renderGen
      );
    } else {
      unrankedBody.replaceChildren();
      unrankedSection.classList.add("hidden");
    }

    const refBody = el("ref-tbody");
    renderRowsBatched(
      refBody,
      reference,
      (offer) => {
        const tr = document.createElement("tr");
        tr.appendChild(buildProviderCell(offer));
        tr.appendChild(buildSpecCell(offer));
        const refPriceTd = node("td", "align-right num");
        refPriceTd.appendChild(node("div", "cell-main", unitPrice(offer)));
        const refDeal = buildDealInline(offer, false);
        if (refDeal) refPriceTd.appendChild(refDeal);
        tr.appendChild(refPriceTd);
        tr.appendChild(buildEvidenceCell(offer));

        const reasonTd = document.createElement("td");
        const tags = node("div", "tag-row");
        (offer.reasons || []).forEach((r) => {
          tags.appendChild(node("span", "tag tag-bad", REASON_LABELS[r] || r));
        });
        reasonTd.appendChild(tags);
        tr.appendChild(reasonTd);

        tr.appendChild(buildLinkCell(offer, "直达平台"));
        return tr;
      },
      "参考区当前为空",
      6,
      renderGen
    );
  }

  function renderIntents(intents) {
    const list = el("intent-list");
    list.replaceChildren();
    const items = Array.isArray(intents) ? intents : [];
    const enabledCount = items.filter((i) => i.enabled).length;
    el("kpi-intents").textContent = `${enabledCount} / ${items.length}`;

    if (!items.length) {
      list.appendChild(node("div", "empty-inline", "暂无愿望单，在上方添加后将自动加速轮询并推送提醒"));
      return;
    }

    items.forEach((item) => {
      const card = node("div", `intent-card ${item.enabled ? "" : "disabled"}`);

      const head = node("div", "intent-head");
      head.appendChild(node("span", "intent-title", `${item.gpu_model_norm} × ${item.gpu_count}`));
      head.appendChild(node("span", `pill ${item.enabled ? "pill-ok" : "pill-muted"}`, item.enabled ? "监控中" : "已暂停"));
      card.appendChild(head);

      const meta = node("div", "intent-meta num");
      meta.appendChild(node("span", "", `时长 ${item.runtime_minutes}m`));
      meta.appendChild(
        node("span", "", item.budget_cny !== null && item.budget_cny !== undefined ? `预算 ≤ ${formatYuan(item.budget_cny)}` : "预算不限")
      );
      if (item.min_vram_gb) {
        meta.appendChild(node("span", "", `显存 ≥ ${item.min_vram_gb}GB`));
      }
      card.appendChild(meta);

      const actions = node("div", "intent-actions");
      const toggleBtn = node("button", "btn btn-secondary btn-xs", item.enabled ? "暂停" : "启用");
      toggleBtn.type = "button";
      toggleBtn.addEventListener("click", () => toggleIntent(item));

      const delBtn = node("button", "btn btn-danger-ghost", "删除");
      delBtn.type = "button";
      delBtn.addEventListener("click", () => deleteIntent(item.intent_id));

      actions.appendChild(toggleBtn);
      actions.appendChild(delBtn);
      card.appendChild(actions);
      list.appendChild(card);
    });
  }

  function appendEvent(kind, summary, variant = "") {
    const log = el("event-log");
    const placeholder = log.querySelector(".event-item.muted");
    if (placeholder) placeholder.remove();

    const li = node("li", `event-item ${variant}`);
    const head = node("div", "event-head");
    head.appendChild(node("span", "", kind));
    head.appendChild(node("span", "num", new Date().toLocaleTimeString("zh-CN", { hour12: false })));
    li.appendChild(head);
    li.appendChild(node("div", "", summary));
    log.prepend(li);

    while (log.children.length > 40) {
      log.lastElementChild.remove();
    }
  }

  function buildOffersQuery() {
    const params = new URLSearchParams();
    params.set("runtime_minutes", String(state.runtimeMinutes));
    if (state.gpuModel) params.set("gpu_model", state.gpuModel);
    if (state.gpuCount) params.set("gpu_count", state.gpuCount);
    if (state.maxCost) params.set("max_cost", state.maxCost);
    if (state.section && state.section !== "all") params.set("section", state.section);
    return `/api/v1/offers?${params.toString()}`;
  }

  async function loadOffers() {
    const generation = ++state.generation.offers;
    let data;
    try {
      data = await apiJson(buildOffersQuery());
    } catch (err) {
      if (generation !== state.generation.offers) return;
      renderOffers({runtime_minutes: state.runtimeMinutes});
      el("last-updated").textContent = "报价同步失败";
      throw err;
    }
    if (generation !== state.generation.offers) return;
    renderOffers(data);
    el("last-updated").textContent = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  }

  async function loadHealth() {
    const generation = ++state.generation.health;
    const data = await apiJson("/api/v1/health");
    if (generation === state.generation.health) renderHealth(data);
  }

  async function loadIntents() {
    const generation = ++state.generation.intents;
    const data = await apiJson("/api/v1/intents");
    if (generation === state.generation.intents) renderIntents(data);
  }

  function svgNode(ns, tag, attrs, text) {
    const element = document.createElementNS(ns, tag);
    if (attrs) {
      Object.entries(attrs).forEach(([k, v]) => {
        if (v !== undefined && v !== null) element.setAttribute(k, String(v));
      });
    }
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  }

  function intervalStatusMeta(item) {
    if (item.availability === "unavailable") {
      return { label: "确认缺货", tagCls: "tag-bad", color: "#ef4444" };
    }
    if (item.availability === "available" && item.price !== null && item.price !== undefined) {
      return { label: "有货实价", tagCls: "tag-ok", color: "#22c55e" };
    }
    if (item.availability === "available") {
      return { label: "有货无实价", tagCls: "tag-warn", color: "#eab308" };
    }
    return { label: "未知", tagCls: "", color: "#94a3b8" };
  }

  function renderTrendSummary(data) {
    const summary = el("trend-summary");
    summary.replaceChildren();
    const deal = data.deal || {};
    const unit = priceUnitLabel(data.price_unit || deal.price_unit);
    const hours = data.window_hours || deal.window_hours || state.trend.windowHours;

    const comparable = Boolean(state.trend.ranked && deal.badge_eligible !== false);
    const showGood = comparable && deal.is_good_deal === true;
    const statusCard = node("div", `trend-metric ${showGood ? "good" : ""}`);
    if (comparable) {
      statusCard.appendChild(node("span", "trend-metric-label", `近 ${hours}h 基础价好价判定`));
      statusCard.appendChild(
        node("strong", "trend-metric-val", showGood ? "命中好价" : "未达好价标准")
      );
      statusCard.appendChild(
        node(
          "span",
          "trend-metric-sub",
          showGood ? "基础规范价 ≤ P20 且样本达标" : "按基础规范价口径判定，详见下方原因"
        )
      );
    } else {
      statusCard.appendChild(node("span", "trend-metric-label", `近 ${hours}h 基础价参考`));
      statusCard.appendChild(node("strong", "trend-metric-val", "不标可比好价"));
      statusCard.appendChild(
        node(
          "span",
          "trend-metric-sub",
          state.trend.bucket === "unranked"
            ? "估价不完整（含未知附加费），仅展示基础价历史"
            : "参考区条目，仅作历史基础价参考"
        )
      );
    }
    summary.appendChild(statusCard);

    const cards = [
      {
        label: `当前基础规范价 (${unit})`,
        val: deal.current_price ? formatYuan(deal.current_price) : "无有效现价",
        sub: deal.current_price ? "基础价已通过实价与有效期校验" : "缺货/过期/非实价不标好价",
      },
      {
        label: `时间加权基础均价 (${unit})`,
        val: deal.weighted_mean ? formatYuan(deal.weighted_mean) : "-",
        sub: `有效有货 ${formatDurationSeconds(deal.priced_seconds)}`,
      },
      {
        label: `时间加权基础 P20 (${unit})`,
        val: deal.p20 ? formatYuan(deal.p20) : "-",
        sub: "第 20 百分位基础价门槛",
      },
      {
        label: "双覆盖率（门槛 ≥ 80%）",
        val: `查 ${formatPercent(deal.query_coverage)}`,
        sub: `价 ${deal.price_coverage !== null && deal.price_coverage !== undefined ? formatPercent(deal.price_coverage) : "无有货样本"}`,
      },
    ];

    cards.forEach((c) => {
      const card = node("div", "trend-metric");
      card.appendChild(node("span", "trend-metric-label", c.label));
      card.appendChild(node("strong", "trend-metric-val num", c.val));
      card.appendChild(node("span", "trend-metric-sub num", c.sub));
      summary.appendChild(card);
    });

    const reasonsBox = el("trend-reasons");
    reasonsBox.replaceChildren();
    const reasons = Array.isArray(deal.reasons) ? deal.reasons : [];
    if (reasons.length) {
      reasonsBox.classList.remove("hidden");
      reasons.forEach((r) => {
        reasonsBox.appendChild(node("span", "tag tag-warn", DEAL_REASON_LABELS[r] || r));
      });
    } else {
      reasonsBox.classList.add("hidden");
    }
  }

  function renderTrendSvg(data) {
    const svg = el("trend-svg");
    const hoverEl = el("trend-hover-readout");
    const ns = svg.namespaceURI;
    svg.replaceChildren();
    hoverEl.textContent = "悬停曲线查看时段详情";

    const W = 760;
    const H = 270;
    const padL = 68;
    const padR = 24;
    const padT = 18;
    const padB = 42;
    const trackH = 10;
    const trackGap = 8;
    const plotW = W - padL - padR;
    const trackY = H - padB - trackH;
    const plotBottom = trackY - trackGap;
    const plotH = plotBottom - padT;

    const t0 = Date.parse(data.window_start);
    const t1 = Date.parse(data.window_end);
    const spanMs = Math.max(1, t1 - t0);
    const xOf = (ms) => padL + ((Math.min(t1, Math.max(t0, ms)) - t0) / spanMs) * plotW;

    const intervals = Array.isArray(data.intervals) ? data.intervals : [];
    const deal = data.deal || {};
    const unit = priceUnitLabel(data.price_unit || deal.price_unit);

    // Background frame
    svg.appendChild(
      svgNode(ns, "rect", {
        x: padL,
        y: padT,
        width: plotW,
        height: plotH,
        fill: "#ffffff",
        stroke: "#e2e8f0",
        "stroke-width": 1,
      })
    );

    // Highlight unobserved gaps (> 60s) honestly as blank intervals
    const gaps = [];
    let cursor = t0;
    intervals.forEach((item) => {
      const s = Date.parse(item.start);
      const e = Date.parse(item.end);
      if (Number.isFinite(s) && s - cursor > 60000) {
        gaps.push([cursor, s]);
      }
      if (Number.isFinite(e) && e > cursor) cursor = e;
    });
    if (t1 - cursor > 60000) {
      gaps.push([cursor, t1]);
    }
    gaps.forEach(([gs, ge]) => {
      const gx = xOf(gs);
      const gw = Math.max(1.5, xOf(ge) - gx);
      const gapRect = svgNode(ns, "rect", {
        x: gx.toFixed(2),
        y: padT,
        width: gw.toFixed(2),
        height: plotH,
        fill: "#f1f5f9",
        "fill-opacity": 0.85,
      });
      const tip = `缺测/未知：${formatDateTime(new Date(gs).toISOString(), true)} ~ ${formatDateTime(new Date(ge).toISOString(), true)}（${formatDurationSeconds((ge - gs) / 1000)}，不填零）`;
      gapRect.appendChild(svgNode(ns, "title", null, tip));
      gapRect.addEventListener("mouseenter", () => {
        hoverEl.textContent = tip;
      });
      gapRect.addEventListener("mouseleave", () => {
        hoverEl.textContent = "悬停曲线查看时段详情";
      });
      svg.appendChild(gapRect);
    });

    const priceValues = [];
    intervals.forEach((item) => {
      if (item.availability === "available" && item.price !== null && item.price !== undefined) {
        const n = Number(item.price);
        if (Number.isFinite(n)) priceValues.push(n);
      }
    });
    [deal.weighted_mean, deal.p20, deal.current_price].forEach((raw) => {
      if (raw !== null && raw !== undefined) {
        const n = Number(raw);
        if (Number.isFinite(n)) priceValues.push(n);
      }
    });

    if (!priceValues.length) {
      svg.appendChild(
        svgNode(
          ns,
          "text",
          {
            x: padL + plotW / 2,
            y: padT + plotH / 2,
            "text-anchor": "middle",
            fill: "#64748b",
            "font-size": 13,
          },
          "当前窗口暂无有效历史实价（缺测与缺货段绝不填零）"
        )
      );
    } else {
      const rawMin = Math.min(...priceValues);
      const rawMax = Math.max(...priceValues);
      let yMin;
      let yMax;
      if (rawMax === rawMin) {
        const delta = rawMin > 0 ? Math.max(rawMin * 0.15, 0.1) : 1;
        yMin = Math.max(0, rawMin - delta);
        yMax = rawMax + delta;
      } else {
        const pad = (rawMax - rawMin) * 0.14;
        yMin = Math.max(0, rawMin - pad);
        yMax = rawMax + pad;
      }
      const ySpan = Math.max(1e-9, yMax - yMin);
      const yOf = (val) => plotBottom - ((val - yMin) / ySpan) * plotH;

      // Y-axis horizontal grid lines
      const ticks = 4;
      for (let i = 0; i <= ticks; i++) {
        const ratio = i / ticks;
        const val = yMin + (yMax - yMin) * ratio;
        const y = yOf(val);
        svg.appendChild(
          svgNode(ns, "line", {
            x1: padL,
            y1: y.toFixed(2),
            x2: padL + plotW,
            y2: y.toFixed(2),
            stroke: "#e2e8f0",
            "stroke-dasharray": i === 0 ? null : "2 3",
          })
        );
        svg.appendChild(
          svgNode(
            ns,
            "text",
            {
              x: padL - 8,
              y: (y + 4).toFixed(2),
              "text-anchor": "end",
              fill: "#64748b",
              "font-size": 11,
            },
            formatYAxisYuan(val)
          )
        );
      }

      // Draw step price segments (strictly disconnected across gaps / unavailable / unpriced)
      let prevPricedEnd = null;
      let prevPricedY = null;
      intervals.forEach((item) => {
        const s = Date.parse(item.start);
        const e = Date.parse(item.end);
        if (!Number.isFinite(s) || !Number.isFinite(e) || e <= s) return;
        const isPriced =
          item.availability === "available" && item.price !== null && item.price !== undefined;
        if (!isPriced) {
          prevPricedEnd = null;
          prevPricedY = null;
          return;
        }
        const val = Number(item.price);
        if (!Number.isFinite(val)) {
          prevPricedEnd = null;
          prevPricedY = null;
          return;
        }
        const x1 = xOf(s);
        const x2 = xOf(e);
        const y = yOf(val);
        const w = Math.max(1.2, x2 - x1);

        // Subtle area fill under valid priced segment
        svg.appendChild(
          svgNode(ns, "rect", {
            x: x1.toFixed(2),
            y: y.toFixed(2),
            width: w.toFixed(2),
            height: Math.max(0, plotBottom - y).toFixed(2),
            fill: "#0f62fe",
            "fill-opacity": 0.08,
          })
        );

        // Vertical connector ONLY when touching (<= 1s clock seam)
        if (prevPricedEnd !== null && prevPricedY !== null && Math.abs(s - prevPricedEnd) <= 1000) {
          svg.appendChild(
            svgNode(ns, "line", {
              x1: x1.toFixed(2),
              y1: prevPricedY.toFixed(2),
              x2: x1.toFixed(2),
              y2: y.toFixed(2),
              stroke: "#0f62fe",
              "stroke-width": 2,
            })
          );
        }

        svg.appendChild(
          svgNode(ns, "line", {
            x1: x1.toFixed(2),
            y1: y.toFixed(2),
            x2: Math.max(x1 + 1.2, x2).toFixed(2),
            y2: y.toFixed(2),
            stroke: "#0f62fe",
            "stroke-width": 2.5,
            "stroke-linecap": "butt",
          })
        );

        const tip = `${formatDateTime(item.start, true)} ~ ${formatDateTime(item.end, true)}（${formatDurationSeconds((e - s) / 1000)}）· 有货实价 ${formatYuan(item.price)} ${unit}`;
        const hitRect = svgNode(ns, "rect", {
          x: x1.toFixed(2),
          y: padT,
          width: Math.max(6, w).toFixed(2),
          height: plotH,
          fill: "transparent",
        });
        hitRect.appendChild(svgNode(ns, "title", null, tip));
        hitRect.addEventListener("mouseenter", () => {
          hoverEl.textContent = tip;
        });
        hitRect.addEventListener("mouseleave", () => {
          hoverEl.textContent = "悬停曲线查看时段详情";
        });
        svg.appendChild(hitRect);

        prevPricedEnd = e;
        prevPricedY = y;
      });

      // Reference lines: Weighted Mean & P20
      const meanVal = deal.weighted_mean !== null && deal.weighted_mean !== undefined ? Number(deal.weighted_mean) : null;
      const p20Val = deal.p20 !== null && deal.p20 !== undefined ? Number(deal.p20) : null;
      const meanY = meanVal !== null && Number.isFinite(meanVal) ? yOf(meanVal) : null;
      const p20Y = p20Val !== null && Number.isFinite(p20Val) ? yOf(p20Val) : null;
      const closeLabels = meanY !== null && p20Y !== null && Math.abs(meanY - p20Y) < 14;

      if (meanY !== null) {
        svg.appendChild(
          svgNode(ns, "line", {
            x1: padL,
            y1: meanY.toFixed(2),
            x2: padL + plotW,
            y2: meanY.toFixed(2),
            stroke: "#475569",
            "stroke-width": 1.4,
            "stroke-dasharray": "5 4",
          })
        );
        const labelY = closeLabels ? meanY - 5 : Math.max(padT + 11, meanY - 4);
        svg.appendChild(
          svgNode(
            ns,
            "text",
            {
              x: padL + plotW - 4,
              y: labelY.toFixed(2),
              "text-anchor": "end",
              fill: "#475569",
              "font-size": 10.5,
              "font-weight": 600,
            },
            `均价 ${formatYuan(deal.weighted_mean)}`
          )
        );
      }

      if (p20Y !== null) {
        svg.appendChild(
          svgNode(ns, "line", {
            x1: padL,
            y1: p20Y.toFixed(2),
            x2: padL + plotW,
            y2: p20Y.toFixed(2),
            stroke: "#15803d",
            "stroke-width": 1.5,
            "stroke-dasharray": "3 3",
          })
        );
        const labelY = closeLabels ? p20Y + 11 : Math.min(plotBottom - 4, p20Y + 11);
        svg.appendChild(
          svgNode(
            ns,
            "text",
            {
              x: padL + plotW - 4,
              y: labelY.toFixed(2),
              "text-anchor": "end",
              fill: "#15803d",
              "font-size": 10.5,
              "font-weight": 600,
            },
            `P20 ${formatYuan(deal.p20)}`
          )
        );
      }

      // Current price marker at window right edge
      if (deal.current_price !== null && deal.current_price !== undefined) {
        const curVal = Number(deal.current_price);
        if (Number.isFinite(curVal)) {
          const cy = yOf(curVal);
          const dot = svgNode(ns, "circle", {
            cx: (padL + plotW).toFixed(2),
            cy: cy.toFixed(2),
            r: 4.5,
            fill: deal.is_good_deal ? "#15803d" : "#0f62fe",
            stroke: "#ffffff",
            "stroke-width": 1.5,
          });
          dot.appendChild(
            svgNode(ns, "title", null, `当前规范价：${formatYuan(deal.current_price)} ${unit}`)
          );
          svg.appendChild(dot);
        }
      }
    }

    // Bottom availability/status track
    svg.appendChild(
      svgNode(ns, "rect", {
        x: padL,
        y: trackY,
        width: plotW,
        height: trackH,
        rx: 2,
        fill: "#f1f5f9",
        stroke: "#cbd5e1",
        "stroke-width": 0.8,
      })
    );
    svg.appendChild(
      svgNode(
        ns,
        "text",
        {
          x: padL - 8,
          y: trackY + trackH - 1,
          "text-anchor": "end",
          fill: "#64748b",
          "font-size": 10,
        },
        "状态带"
      )
    );

    intervals.forEach((item) => {
      const s = Date.parse(item.start);
      const e = Date.parse(item.end);
      if (!Number.isFinite(s) || !Number.isFinite(e) || e <= s) return;
      const meta = intervalStatusMeta(item);
      const sx = xOf(s);
      const sw = Math.max(1.5, xOf(e) - sx);
      const bar = svgNode(ns, "rect", {
        x: sx.toFixed(2),
        y: trackY,
        width: sw.toFixed(2),
        height: trackH,
        fill: meta.color,
      });
      const priceText = item.price !== null && item.price !== undefined ? ` · ${formatYuan(item.price)} ${unit}` : "";
      const tip = `${formatDateTime(item.start, true)} ~ ${formatDateTime(item.end, true)}（${formatDurationSeconds((e - s) / 1000)}）· ${meta.label}${priceText}`;
      bar.appendChild(svgNode(ns, "title", null, tip));
      bar.addEventListener("mouseenter", () => {
        hoverEl.textContent = tip;
      });
      bar.addEventListener("mouseleave", () => {
        hoverEl.textContent = "悬停曲线查看时段详情";
      });
      svg.appendChild(bar);
    });

    // X-axis ticks
    const xTicks = 5;
    for (let i = 0; i <= xTicks; i++) {
      const ratio = i / xTicks;
      const ms = t0 + spanMs * ratio;
      const x = padL + plotW * ratio;
      const anchor = i === 0 ? "start" : i === xTicks ? "end" : "middle";
      svg.appendChild(
        svgNode(ns, "line", {
          x1: x.toFixed(2),
          y1: trackY + trackH,
          x2: x.toFixed(2),
          y2: trackY + trackH + 4,
          stroke: "#94a3b8",
        })
      );
      svg.appendChild(
        svgNode(
          ns,
          "text",
          {
            x: x.toFixed(2),
            y: H - 12,
            "text-anchor": anchor,
            fill: "#64748b",
            "font-size": 10.5,
          },
          formatAxisTick(ms, data.window_hours || 168)
        )
      );
    }
  }

  function renderTrendTable(data) {
    const tbody = el("trend-tbody");
    tbody.replaceChildren();
    el("trend-window-range").textContent =
      `窗口 ${formatDateTime(data.window_start, true)} ~ ${formatDateTime(data.window_end, true)}`;

    const noteEl = el("trend-note");
    if (data.truncated) {
      noteEl.textContent = "已按上限展示最新 2000 段曲线轨迹，上方均价 / P20 / 覆盖率仍基于完整窗口计算。";
      noteEl.classList.remove("hidden");
    } else {
      noteEl.classList.add("hidden");
    }

    const intervals = Array.isArray(data.intervals) ? data.intervals : [];
    if (!intervals.length) {
      const tr = document.createElement("tr");
      const td = node("td", "empty-cell", "该窗口内暂无已落库的观测区间");
      td.colSpan = 5;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    const recent = intervals.slice(-12).reverse();
    const unit = priceUnitLabel(data.price_unit);
    recent.forEach((item) => {
      const tr = document.createElement("tr");
      tr.appendChild(node("td", "num", formatDateTime(item.start)));
      tr.appendChild(node("td", "num", formatDateTime(item.end)));
      const durSec = Math.max(0, (Date.parse(item.end) - Date.parse(item.start)) / 1000);
      tr.appendChild(node("td", "align-right num", formatDurationSeconds(durSec)));

      const statusTd = document.createElement("td");
      const meta = intervalStatusMeta(item);
      statusTd.appendChild(node("span", `tag ${meta.tagCls}`, meta.label));
      tr.appendChild(statusTd);

      const priceText =
        item.price !== null && item.price !== undefined ? `${formatYuan(item.price)} ${unit}` : "-";
      tr.appendChild(node("td", "align-right num", priceText));
      tbody.appendChild(tr);
    });
  }

  function trendBindingKey() {
    return `${state.trend.source}|${state.trend.configHash}|${state.trend.windowHours}`;
  }

  function clearTrendBody(statusText) {
    el("trend-summary").replaceChildren();
    const reasonsBox = el("trend-reasons");
    reasonsBox.replaceChildren();
    reasonsBox.classList.add("hidden");
    el("trend-svg").replaceChildren();
    el("trend-hover-readout").textContent = statusText || "悬停曲线查看时段详情";
    const noteEl = el("trend-note");
    noteEl.textContent = "";
    noteEl.classList.add("hidden");
    el("trend-window-range").textContent = "";
    const tbody = el("trend-tbody");
    tbody.replaceChildren();
    const tr = document.createElement("tr");
    const td = node("td", "empty-cell", statusText || "等待加载...");
    td.colSpan = 5;
    tr.appendChild(td);
    tbody.appendChild(tr);
    state.trend.renderedKey = "";
    state.trend.renderedData = null;
    state.trend.renderedAt = "";
  }

  function invalidateTrendLiveState(reasonText) {
    state.generation.history++;
    if (!state.trend.open) return;
    const targetKey = trendBindingKey();
    if (state.trend.renderedData && state.trend.renderedKey === targetKey) {
      const priorDeal = state.trend.renderedData.deal || {};
      const priorReasons = Array.isArray(priorDeal.reasons) ? priorDeal.reasons.slice() : [];
      if (!priorReasons.includes("missing_current_price")) {
        priorReasons.push("missing_current_price");
      }
      const degraded = {
        ...state.trend.renderedData,
        deal: {
          ...priorDeal,
          current_price: null,
          is_good_deal: false,
          reasons: priorReasons,
        },
      };
      renderTrendSummary(degraded);
      renderTrendSvg(degraded);
      renderTrendTable(degraded);
      const sourceTag = state.trend.source.slice(0, 8);
      const notice = `历史快照来源 ${sourceTag} / ${state.trend.configHash}（采集于 ${state.trend.renderedAt}）· ${reasonText}，已撤下实时现价与好价判定`;
      el("trend-subtitle").textContent = notice;
      const noteEl = el("trend-note");
      noteEl.textContent = notice;
      noteEl.classList.remove("hidden");
      return;
    }
    clearTrendBody(reasonText);
    el("trend-subtitle").textContent = `${state.trend.configHash} · ${reasonText}`;
  }

  async function loadTrend() {
    if (!state.trend.open || !state.trend.source || !state.trend.configHash) return;
    const targetKey = trendBindingKey();
    const generation = ++state.generation.history;
    if (state.trend.renderedKey !== targetKey) {
      clearTrendBody(`正在加载近 ${state.trend.windowHours} 小时数据...`);
    }
    const params = new URLSearchParams({
      source: state.trend.source,
      config_hash: state.trend.configHash,
      window_hours: String(state.trend.windowHours),
    });
    el("trend-subtitle").textContent = `${state.trend.configHash} · 正在加载近 ${state.trend.windowHours} 小时数据...`;

    let data;
    try {
      data = await apiJson(`/api/v1/history?${params.toString()}`);
    } catch (err) {
      if (generation !== state.generation.history || !state.trend.open || targetKey !== trendBindingKey()) {
        return;
      }
      if (state.trend.renderedKey === targetKey && state.trend.renderedData) {
        invalidateTrendLiveState(`刷新失败：${err.message}`);
      } else {
        clearTrendBody(`加载失败：${err.message}`);
        el("trend-subtitle").textContent = `${state.trend.configHash} · 加载失败：${err.message}`;
      }
      showToast(`趋势加载失败：${err.message}`, "err");
      return;
    }
    if (generation !== state.generation.history || !state.trend.open || targetKey !== trendBindingKey()) {
      return;
    }

    state.trend.renderedKey = targetKey;
    state.trend.renderedData = data;
    state.trend.renderedAt = formatDateTime(new Date().toISOString());
    const unit = priceUnitLabel(data.price_unit);
    el("trend-subtitle").textContent = `配置 ${data.config_hash} · 历史口径 ${unit} · 共 ${data.intervals.length} 段归一化区间`;
    renderTrendSummary(data);
    renderTrendSvg(data);
    renderTrendTable(data);
  }

  function syncTrendWindowButtons() {
    document.querySelectorAll("#trend-windows .chip").forEach((chip) => {
      chip.classList.toggle("active", Number(chip.dataset.hours) === state.trend.windowHours);
    });
  }

  function openTrend(offer) {
    state.trend.open = true;
    state.trend.source = offer.source;
    state.trend.configHash = offer.config_hash;
    state.trend.title = offerDisplayTitle(offer);
    state.trend.windowHours = 168;
    state.trend.ranked = Boolean(offer.ranked === true && offer.evidence_live !== false);
    state.trend.bucket = offer.bucket || (state.trend.ranked ? "live" : "reference");

    el("trend-title").textContent = state.trend.title;
    syncTrendWindowButtons();
    if (state.trend.renderedKey !== trendBindingKey()) {
      clearTrendBody("正在加载新配置趋势...");
    }
    el("trend-modal").classList.remove("hidden");
    loadTrend();
  }

  function closeTrend() {
    state.trend.open = false;
    state.generation.history++;
    clearTrendBody("悬停曲线查看时段详情");
    el("trend-modal").classList.add("hidden");
  }

  async function loadAll() {
    const tasks = [loadHealth(), loadOffers(), loadIntents()];
    if (state.trend.open) tasks.push(loadTrend());
    await Promise.all(tasks);
  }

  function scheduleReload() {
    if (state.refreshTimer !== null) return;
    state.refreshTimer = window.setTimeout(async () => {
      state.refreshTimer = null;
      try {
        await loadAll();
      } catch (err) {
        showToast(`刷新数据失败：${err.message}`, "err");
      }
    }, 250);
  }

  async function triggerManualRefresh() {
    const btn = el("refresh-btn");
    btn.disabled = true;
    btn.textContent = "刷新中...";
    try {
      const res = await apiJson("/api/v1/refresh", { method: "POST" });
      await loadAll();
      const results = Array.isArray(res.results) ? res.results : [];
      const summary = results.map((r) => `${r.status}${r.version ? ` v${r.version}` : ""}`).join("，") || "完成";
      showToast(`手动刷新完成：${summary}`);
    } catch (err) {
      showToast(`手动刷新失败：${err.message}`, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "立即刷新";
    }
  }

  async function createIntent(event) {
    event.preventDefault();
    const errEl = el("intent-error");
    errEl.classList.add("hidden");

    const gpuModel = el("intent-gpu").value.trim();
    const gpuCount = positiveInt(el("intent-count").value, 1024);
    const runtimeMinutes = positiveInt(el("intent-runtime").value, 525600);
    const budgetRaw = el("intent-budget").value.trim();
    const vramRaw = el("intent-vram").value.trim();

    const vram = vramRaw === "" ? null : positiveInt(vramRaw, 1048576);
    if (!gpuModel || !gpuCount || !runtimeMinutes || (vramRaw && !vram)) {
      errEl.textContent = "请填写卡型，卡数、时长和显存须为范围内的十进制正整数。";
      errEl.classList.remove("hidden");
      return;
    }

    const body = {
      gpu_model_norm: gpuModel,
      gpu_count: gpuCount,
      runtime_minutes: runtimeMinutes,
      budget_cny: budgetRaw === "" ? null : budgetRaw,
      min_vram_gb: vram,
    };

    try {
      await apiJson("/api/v1/intents", { method: "POST", body: JSON.stringify(body) });
      el("intent-gpu").value = "";
      el("intent-budget").value = "";
      el("intent-vram").value = "";
      await loadIntents();
      showToast(`已添加愿望单：${gpuModel} × ${gpuCount}`);
    } catch (err) {
      errEl.textContent = `创建失败：${err.message}`;
      errEl.classList.remove("hidden");
    }
  }

  async function toggleIntent(item) {
    try {
      await apiJson(`/api/v1/intents/${encodeURIComponent(item.intent_id)}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled: !item.enabled }),
      });
      await loadIntents();
    } catch (err) {
      showToast(`更新愿望单失败：${err.message}`, "err");
    }
  }

  async function deleteIntent(intentId) {
    try {
      await apiJson(`/api/v1/intents/${encodeURIComponent(intentId)}`, { method: "DELETE" });
      await loadIntents();
      showToast("已删除愿望单");
    } catch (err) {
      showToast(`删除愿望单失败：${err.message}`, "err");
    }
  }

  function setSseState(connected, label) {
    const badge = el("sse-badge");
    badge.className = `pill ${connected ? "pill-ok" : "pill-warn"}`;
    el("sse-text").textContent = label;
  }

  function connectSse() {
    if (state.eventSource) {
      state.eventSource.close();
    }
    const source = new EventSource("/api/v1/events/stream");
    state.eventSource = source;

    source.onopen = () => {
      setSseState(true, "实时流已连接");
      scheduleReload();
    };

    source.onerror = () => {
      setSseState(false, "实时流重连中...");
      state.generation.offers++;
      renderOffers({runtime_minutes: state.runtimeMinutes});
      invalidateTrendLiveState("实时流断开重连中");
      scheduleReload();
    };

    source.addEventListener("heartbeat", (ev) => {
      setSseState(true, "实时流已连接");
      // A heartbeat confirms connectivity only. It cannot renew a quote.
    });

    source.addEventListener("snapshot", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        appendEvent("快照更新", `版本 v${data.version} · 共 ${data.count} 条报价`);
      } catch {
        appendEvent("快照更新", "收到新快照");
      }
      scheduleReload();
    });

    source.addEventListener("health", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        appendEvent("健康灯变更", `${data.product} (${data.region}) -> ${data.status}`);
      } catch {
        appendEvent("健康灯变更", "平台健康状态已更新");
      }
      scheduleReload();
    });

    source.addEventListener("intent_hit", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        const text = `愿望单命中！报价 ${data.offer_id}，预计总价 ${formatYuan(data.effective_task_cost)}`;
        appendEvent(data.replay ? "历史命中回放" : "愿望单命中", text, "hit");
        if (!data.replay) showToast(text, "hit");
      } catch {
        appendEvent("愿望单命中", "检测到符合预算的实时有货报价", "hit");
      }
      scheduleReload();
    });

    source.addEventListener("alert", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        const text = `告警：${data.product} (${data.endpoint}) 原因 ${data.reason}`;
        appendEvent("平台告警", text, "alert");
        showToast(text, "err");
      } catch {
        appendEvent("平台告警", "收到平台红灯告警", "alert");
      }
      scheduleReload();
    });

    source.addEventListener("resync", () => {
      appendEvent("事件游标重置", "历史事件已归档，正在执行全量同步");
      scheduleReload();
    });
  }

  function applyFilters() {
    const minutes = positiveInt(el("runtime-input").value, 525600);
    const count = el("count-filter").value.trim();
    if (count && !positiveInt(count, 1024)) {
      showToast("卡数须为 1 至 1024 的整数", "err");
      return;
    }
    if (!minutes) {
      showToast("预计运行时长须为 1 ~ 525600 的整数分钟", "err");
      return;
    }
    state.runtimeMinutes = minutes;
    state.gpuModel = el("gpu-filter").value.trim();
    state.gpuCount = el("count-filter").value.trim();
    state.maxCost = el("max-cost-filter").value.trim();
    state.section = el("section-filter").value;

    document.querySelectorAll(".chip[data-minutes]").forEach((chip) => {
      chip.classList.toggle("active", Number(chip.dataset.minutes) === minutes);
    });
    syncRefCollapse();

    renderOffers({runtime_minutes: minutes});
    loadOffers().catch((err) => showToast(`筛选失败：${err.message}`, "err"));
  }

  function resetFilters() {
    el("runtime-input").value = "120";
    el("gpu-filter").value = "";
    el("count-filter").value = "";
    el("max-cost-filter").value = "";
    el("section-filter").value = "all";
    applyFilters();
  }

  function bindEvents() {
    el("refresh-btn").addEventListener("click", triggerManualRefresh);
    el("apply-filter-btn").addEventListener("click", applyFilters);
    el("reset-filter-btn").addEventListener("click", resetFilters);
    el("intent-form").addEventListener("submit", createIntent);
    el("clear-events-btn").addEventListener("click", () => {
      const log = el("event-log");
      log.replaceChildren(node("li", "event-item muted", "事件显示已清空，等待新事件..."));
    });

    document.querySelectorAll(".chip[data-minutes]").forEach((chip) => {
      chip.addEventListener("click", () => {
        el("runtime-input").value = chip.dataset.minutes || "120";
        applyFilters();
      });
    });

    el("ref-section").addEventListener("toggle", () => {
      const detailsEl = el("ref-section");
      if (!detailsEl) return;
      if (!detailsEl.open && state.section === "reference") {
        state.refExpanded = false;
        el("section-filter").value = "all";
        applyFilters();
        return;
      }
      state.refExpanded = detailsEl.open;
      syncRefCollapse();
    });

    ["runtime-input", "gpu-filter", "count-filter", "max-cost-filter"].forEach((id) => {
      el(id).addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          applyFilters();
        }
      });
    });

    el("section-filter").addEventListener("change", applyFilters);

    el("trend-close-btn").addEventListener("click", closeTrend);
    el("trend-modal").addEventListener("click", (ev) => {
      if (ev.target === el("trend-modal")) closeTrend();
    });
    document.querySelectorAll("#trend-windows .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        const hours = positiveInt(chip.dataset.hours || "", 720);
        if (!hours) return;
        state.trend.windowHours = hours;
        syncTrendWindowButtons();
        if (state.trend.renderedKey !== trendBindingKey()) {
          clearTrendBody(`正在加载近 ${hours} 小时数据...`);
        }
        loadTrend();
      });
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && state.trend.open) closeTrend();
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    bindEvents();
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        state.generation.offers++;
        renderOffers({runtime_minutes: state.runtimeMinutes});
        invalidateTrendLiveState("页面恢复同步中");
        scheduleReload();
      }
    });
    connectSse();
    try {
      await loadAll();
    } catch (err) {
      showToast(`初始化加载失败：${err.message}`, "err");
    }
  });
})();

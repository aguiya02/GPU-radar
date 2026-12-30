"use strict";

(() => {
  const PROVIDER_NAMES = {
    matpool: "矩池云",
    matpool_gpu: "矩池云",
    compshare: "优云智算",
    compshare_gpu: "优云智算",
    aliyun: "阿里云 ECS",
    tencent: "腾讯云 CVM",
    autodl: "AutoDL",
    gpushare: "恒源云",
    suanjiayun: "算家云",
    suanjiayun_gpu: "算家云",
    virtaicloud: "趋动云",
    gpuhome: "智川云",
    gpuhome_gpu: "智川云",
    aigalaxy: "智星云",
    aigalaxy_gpu: "智星云",
    xiangongyun: "仙宫云",
    xiangongyun_gpu: "仙宫云",
    mock: "Mock 演练源",
    "mock-gpu": "Mock 演练源",
  };

  const PROVIDER_LOGOS = {
    matpool: "/static/logos/matpool.svg",
    matpool_gpu: "/static/logos/matpool.svg",
    compshare: "/static/logos/compshare.ico",
    compshare_gpu: "/static/logos/compshare.ico",
    autodl: "/static/logos/autodl.png",
    gpushare: "/static/logos/gpushare.webp",
    suanjiayun: "/static/logos/suanjiayun.png",
    suanjiayun_gpu: "/static/logos/suanjiayun.png",
    gpuhome: "/static/logos/gpuhome.png",
    gpuhome_gpu: "/static/logos/gpuhome.png",
    aigalaxy: "/static/logos/aigalaxy.svg",
    aigalaxy_gpu: "/static/logos/aigalaxy.svg",
    xiangongyun: "/static/logos/xiangongyun.svg",
    xiangongyun_gpu: "/static/logos/xiangongyun.svg",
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
  const MAX_COMPARE_ITEMS = 4;
  const THEME_STORAGE_KEY = "gpu_radar_theme";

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

  const EXTRA_ITEM_LABELS = {
    disk_cost: "磁盘费",
    network_cost: "网络流量费",
    image_cost: "镜像费",
    one_off_cost: "一次性费用",
  };

  const STATUS_META = {
    green: { label: "正常", cls: "pill-ok", dot: "status-dot-green" },
    yellow: { label: "退避/过期", cls: "pill-warn", dot: "status-dot-yellow" },
    red: { label: "暂停", cls: "pill-bad", dot: "status-dot-red" },
    gray: { label: "未就绪", cls: "pill-muted", dot: "status-dot-gray" },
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

  const COUNT_UNIT_LABELS = {
    gpu: "卡",
    machine: "台",
    configuration: "套",
  };

  const ACCESS_MODE_LABELS = {
    PUBLIC: "公开免登",
    AUTH_READONLY: "只读授权",
    AUTH_ORDER: "下单授权",
  };

  const RELAY_STATUS_META = {
    active: { label: "已接力 · 监控中", cls: "pill-ok" },
    synced_standby: { label: "已接力 · 待挂载", cls: "pill-warn" },
    circuit_open: { label: "熔断暂停", cls: "pill-bad" },
    revoke_pending: { label: "已停扫 · 凭据待清理", cls: "pill-bad" },
    unconfigured: { label: "未接力（参考区）", cls: "pill-muted" },
  };

  const RELAY_ERROR_LABELS = {
    auth: "登录态失效 (401/403)",
    rate_limit: "触发平台限流 (429)",
    captcha: "触发人机验证",
    schema: "上游结构异常",
    transport: "上游网络异常",
    partial: "分页读取中断",
  };

  const T2_RELAY_PRODUCTS = new Set(["autodl", "gpushare"]);

  const state = {
    theme: "light",
    runtimeMinutes: 120,
    gpuModel: "",
    gpuCount: "",
    maxCost: "",
    section: "all",
    providerFilter: "",
    sortKey: "cost",
    sortDir: "asc",
    healthExpanded: false,
    healthTotal: 0,
    refExpanded: false,
    lastRefCount: 0,
    knownModels: new Set(),
    knownProviders: new Set(),
    tickerPool: [],
    tickerRuntimeMinutes: 120,
    lastOffersData: null,
    expandedKeys: new Set(),
    compareOrder: [],
    compareMap: new Map(),
    compareRuntimeMinutes: 120,
    compareOpen: false,
    tableRenderSeq: new Map(),
    cmdOpen: false,
    cmdIndex: -1,
    cmdItems: [],
    gpuComboboxes: [],
    eventSource: null,
    refreshTimer: null,
    sliderTimer: null,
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
    relay: {
      open: false,
      data: null,
      token: "",
      tokenGen: 0,
    },
    generation: { offers: 0, health: 0, intents: 0, history: 0, relay: 0 },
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

  function offerKey(offer) {
    return `${offer.source || ""}|${offer.offer_id || ""}|${offer.config_hash || ""}`;
  }

  /* -------- Exact Decimal Arithmetic (BigInt, zero float drift) -------- */

  function pow10(n) {
    let result = 1n;
    for (let i = 0; i < n; i++) result *= 10n;
    return result;
  }

  function parseDecimal(raw) {
    if (raw === null || raw === undefined || raw === "") return null;
    const str = String(raw).trim();
    const match = /^([+-])?(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(str);
    if (!match) return null;
    const sign = match[1] === "-" ? -1n : 1n;
    const whole = match[2];
    const frac = match[3] || "";
    const exp = Number(match[4] || 0);
    if (!Number.isSafeInteger(exp) || Math.abs(exp) > 60) return null;
    const digits = whole + frac;
    const rawScale = frac.length - exp;
    if (rawScale >= 0) {
      return { num: sign * BigInt(digits), scale: rawScale };
    }
    return { num: sign * BigInt(digits) * pow10(-rawScale), scale: 0 };
  }

  function alignDecimals(a, b) {
    const scale = Math.max(a.scale, b.scale);
    const na = a.num * pow10(scale - a.scale);
    const nb = b.num * pow10(scale - b.scale);
    return { na, nb, scale };
  }

  function compareDecimal(rawA, rawB) {
    const a = parseDecimal(rawA);
    const b = parseDecimal(rawB);
    if (!a && !b) return 0;
    if (!a) return 1;
    if (!b) return -1;
    const { na, nb } = alignDecimals(a, b);
    if (na < nb) return -1;
    if (na > nb) return 1;
    return 0;
  }

  function decimalToString(num, scale) {
    const neg = num < 0n;
    const abs = neg ? -num : num;
    const str = abs.toString();
    if (scale <= 0) return (neg ? "-" : "") + str;
    const padded = str.padStart(scale + 1, "0");
    const split = padded.length - scale;
    const whole = padded.slice(0, split);
    const frac = padded.slice(split).replace(/0+$/, "");
    return (neg ? "-" : "") + (frac ? `${whole}.${frac}` : whole);
  }

  function subDecimal(rawA, rawB) {
    const a = parseDecimal(rawA);
    const b = parseDecimal(rawB);
    if (!a || !b) return null;
    const { na, nb, scale } = alignDecimals(a, b);
    return decimalToString(na - nb, scale);
  }

  function divDecimal(rawA, rawB, precision = 6) {
    const a = parseDecimal(rawA);
    const b = parseDecimal(rawB);
    if (!a || !b || b.num === 0n) return null;
    const { na, nb } = alignDecimals(a, b);
    const neg = (na < 0n) !== (nb < 0n);
    const absA = na < 0n ? -na : na;
    const absB = nb < 0n ? -nb : nb;
    const factor = pow10(precision);
    const scaled = absA * factor;
    let q = scaled / absB;
    const rem = scaled % absB;
    if (rem * 2n >= absB) q += 1n;
    return decimalToString(neg && q !== 0n ? -q : q, precision);
  }

  function pctDeviationDecimal(currentRaw, meanRaw) {
    const cur = parseDecimal(currentRaw);
    const mean = parseDecimal(meanRaw);
    if (!cur || !mean || mean.num <= 0n) return null;
    const diff = subDecimal(currentRaw, meanRaw);
    if (diff === null) return null;
    const ratioStr = divDecimal(diff, meanRaw, 5);
    if (ratioStr === null) return null;
    const ratioDec = parseDecimal(ratioStr);
    if (!ratioDec) return null;
    // Multiply by 100 and round to 1 decimal place
    const pctRaw = divDecimal(
      decimalToString(ratioDec.num * 100n, ratioDec.scale),
      "1",
      1
    );
    if (pctRaw === null) return null;
    const parsedPct = parseDecimal(pctRaw);
    if (!parsedPct) return null;
    if (parsedPct.num === 0n) {
      return { sign: "0", text: "持平均价", isLower: false, isHigher: false };
    }
    const isLower = parsedPct.num < 0n;
    const prefix = isLower ? "" : "+";
    return {
      sign: isLower ? "-" : "+",
      text: `${prefix}${pctRaw}%`,
      isLower,
      isHigher: !isLower,
    };
  }

  function perGpuHourlyDecimal(offer) {
    if (!offer || offer.price_basis === "package") return null;
    if (offer.raw_price === null || offer.raw_price === undefined) return null;
    if (offer.price_basis === "per_gpu") return String(offer.raw_price);
    if (offer.price_basis === "per_machine" && offer.gpu_count > 0) {
      return divDecimal(offer.raw_price, String(offer.gpu_count), 6);
    }
    return null;
  }

  function perGbVramHourlyDecimal(offer) {
    const gpuHourly = perGpuHourlyDecimal(offer);
    if (!gpuHourly || !offer.vram_gb || offer.vram_gb <= 0) return null;
    return divDecimal(gpuHourly, String(offer.vram_gb), 6);
  }

  function perGbTaskCostDecimal(offer) {
    if (
      !offer ||
      offer.effective_task_cost === null ||
      offer.effective_task_cost === undefined ||
      !offer.vram_gb ||
      offer.vram_gb <= 0 ||
      !offer.gpu_count ||
      offer.gpu_count <= 0
    ) {
      return null;
    }
    return divDecimal(offer.effective_task_cost, String(offer.vram_gb * offer.gpu_count), 6);
  }

  /* -------- Formatting Helpers -------- */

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

  function formatCompactYuan(value, currency = "CNY") {
    if (value === null || value === undefined || value === "") return "-";
    const raw = String(value);
    if (raw.startsWith("-")) return "-" + formatYuan(raw.slice(1), currency);
    return formatYuan(raw, currency);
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

  function formatCoverageDisplay(raw, okFlag, lowReasonPresent) {
    if (raw === null || raw === undefined || raw === "") return "-";
    const formatted = formatPercent(raw);
    const belowThreshold = okFlag === false || Boolean(lowReasonPresent);
    if (belowThreshold && (formatted === "80%" || compareDecimal(raw, "0.8") >= 0)) {
      return "略低于 80%";
    }
    return formatted;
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

  function formatMinutesShort(minutes) {
    if (minutes % 60 === 0 && minutes >= 60) {
      return `${minutes / 60}h · ${minutes}m`;
    }
    if (minutes > 60) {
      return `${Math.floor(minutes / 60)}h${minutes % 60}m · ${minutes}m`;
    }
    return `${minutes}m`;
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

  function providerLabel(provider) {
    return PROVIDER_NAMES[provider] || provider || "未知平台";
  }

  function offerDisplayTitle(offer) {
    return `${providerLabel(offer.provider)} · ${offer.region} · ${offer.gpu_model_norm} × ${offer.gpu_count}`;
  }

  function showToast(text, kind = "info") {
    const bar = el("toast-bar");
    if (!bar) return;
    const toast = node("div", `toast ${kind === "hit" ? "toast-hit" : kind === "err" ? "toast-err" : ""}`);
    toast.title = text;
    toast.appendChild(node("span", "", text));
    const closeBtn = node("button", "toast-close", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "关闭提示");
    closeBtn.addEventListener("click", () => toast.remove());
    toast.appendChild(closeBtn);
    bar.replaceChildren(toast);
    window.setTimeout(() => {
      if (toast.isConnected) toast.remove();
    }, 6000);
  }

  /* -------- Theme Management (Light / Dark + SVG Sync) -------- */

  function readSavedTheme() {
    try {
      if (typeof localStorage !== "undefined") {
        const saved = localStorage.getItem(THEME_STORAGE_KEY);
        if (saved === "light" || saved === "dark") return saved;
      }
    } catch {
      // Ignore storage access restriction
    }
    try {
      if (typeof window.matchMedia === "function" && window.matchMedia("(prefers-color-scheme: dark)").matches) {
        return "dark";
      }
    } catch {
      // Ignore matchMedia absence
    }
    return "light";
  }

  function applyTheme(theme, persist = true) {
    state.theme = theme === "dark" ? "dark" : "light";
    if (document.documentElement && typeof document.documentElement.setAttribute === "function") {
      document.documentElement.setAttribute("data-theme", state.theme);
    }
    const sun = el("theme-icon-sun");
    const moon = el("theme-icon-moon");
    const btn = el("theme-toggle-btn");
    if (sun && moon) {
      sun.classList.toggle("hidden", state.theme === "dark");
      moon.classList.toggle("hidden", state.theme === "light");
    }
    if (btn) {
      const label = state.theme === "dark" ? "切换至浅色主题" : "切换至暗黑主题";
      btn.title = label;
      btn.setAttribute("aria-label", label);
    }
    if (persist) {
      try {
        if (typeof localStorage !== "undefined") {
          localStorage.setItem(THEME_STORAGE_KEY, state.theme);
        }
      } catch {
        // Ignore storage error
      }
    }
    if (state.trend.open && state.trend.renderedData) {
      renderTrendSvg(state.trend.renderedData);
    }
  }

  function toggleThemeSmooth() {
    const next = state.theme === "dark" ? "light" : "dark";
    const docEl = document.documentElement;
    const prefersReduced =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    const releaseGuard = () => {
      if (docEl && docEl.classList) docEl.classList.remove("theme-switching");
    };

    if (docEl && docEl.classList) docEl.classList.add("theme-switching");

    if (!prefersReduced && typeof document.startViewTransition === "function") {
      try {
        const vt = document.startViewTransition(() => {
          applyTheme(next, true);
        });
        if (vt && vt.finished && typeof vt.finished.finally === "function") {
          vt.finished.finally(releaseGuard);
        } else {
          releaseGuard();
        }
        return;
      } catch {
        // Fall through to synchronous atomic swap
      }
    }

    applyTheme(next, true);
    if (typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(() => {
        window.requestAnimationFrame(releaseGuard);
      });
    } else {
      releaseGuard();
    }
  }

  function getSvgTheme() {
    const isDark = state.theme === "dark";
    const fallback = isDark
      ? {
          bg: "#0f1218",
          grid: "#222733",
          axis: "#8d96a8",
          axisLine: "#444d61",
          gap: "#181c26",
          truncBg: "#171c2b",
          truncStroke: "#475569",
          line: "#ff6a2b",
          mean: "#9aa3b5",
          p20: "#34d399",
          trackBg: "#181c26",
          trackBorder: "#323949",
          dotStroke: "#0f1218",
          greenSolid: "#10b981",
          yellowSolid: "#f59e0b",
          redSolid: "#ef4444",
        }
      : {
          bg: "#ffffff",
          grid: "#e4e4e7",
          axis: "#71717a",
          axisLine: "#a1a1aa",
          gap: "#f4f4f5",
          truncBg: "#eef2ff",
          truncStroke: "#a5b4fc",
          line: "#ff4f00",
          mean: "#52525b",
          p20: "#059669",
          trackBg: "#f4f4f5",
          trackBorder: "#d4d4d8",
          dotStroke: "#ffffff",
          greenSolid: "#10b981",
          yellowSolid: "#f59e0b",
          redSolid: "#ef4444",
        };
    try {
      if (typeof window.getComputedStyle === "function" && document.documentElement) {
        const cs = window.getComputedStyle(document.documentElement);
        const pick = (name, def) => (cs.getPropertyValue(name) || "").trim() || def;
        return {
          bg: pick("--svg-bg", fallback.bg),
          grid: pick("--svg-grid", fallback.grid),
          axis: pick("--svg-axis", fallback.axis),
          axisLine: pick("--svg-axis-line", fallback.axisLine),
          gap: pick("--svg-gap", fallback.gap),
          truncBg: pick("--svg-trunc-bg", fallback.truncBg),
          truncStroke: pick("--svg-trunc-stroke", fallback.truncStroke),
          line: pick("--svg-line", fallback.line),
          mean: pick("--svg-mean", fallback.mean),
          p20: pick("--svg-p20", fallback.p20),
          trackBg: pick("--svg-track-bg", fallback.trackBg),
          trackBorder: pick("--svg-track-border", fallback.trackBorder),
          dotStroke: pick("--svg-dot-stroke", fallback.dotStroke),
          greenSolid: pick("--green-solid", fallback.greenSolid),
          yellowSolid: pick("--yellow-solid", fallback.yellowSolid),
          redSolid: pick("--red-solid", fallback.redSolid),
        };
      }
    } catch {
      // Fallback for synthetic DOM
    }
    return fallback;
  }

  /* -------- HTTP & API -------- */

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
    if (list) {
      list.replaceChildren();
      Array.from(state.knownModels)
        .sort((a, b) => a.localeCompare(b))
        .forEach((model) => {
          const option = document.createElement("option");
          option.value = model;
          list.appendChild(option);
        });
    }
    state.gpuComboboxes.forEach((cb) => {
      if (cb.isOpen()) cb.refresh();
    });
  }

  function closeAllGpuComboboxes(except = null) {
    state.gpuComboboxes.forEach((cb) => {
      if (cb !== except && cb.isOpen()) cb.close();
    });
  }

  function createGpuCombobox(config) {
    const box = el(config.boxId);
    const input = el(config.inputId);
    const toggle = el(config.toggleId);
    const menu = el(config.menuId);
    if (!input || !menu) return null;

    let open = false;
    let activeIdx = -1;
    let items = [];

    const syncActive = () => {
      if (!menu.children) return;
      Array.from(menu.children).forEach((child, idx) => {
        if (child.classList && typeof child.classList.toggle === "function") {
          child.classList.toggle("active", idx === activeIdx);
        }
        if (idx === activeIdx && typeof child.scrollIntoView === "function") {
          child.scrollIntoView({ block: "nearest" });
        }
      });
    };

    const currentSelected = () => String(config.getSelected ? config.getSelected() : input.value || "").trim();

    const render = (filterText = "") => {
      menu.replaceChildren();
      const rawQ = String(filterText || "").trim();
      const q = rawQ.toLowerCase();
      const selectedVal = currentSelected();
      const allModels = Array.from(state.knownModels).sort((a, b) => a.localeCompare(b));
      const filterByQuery = Boolean(q && (!selectedVal || q !== selectedVal.toLowerCase()));
      const matched = filterByQuery
        ? allModels.filter((m) => m.toLowerCase().includes(q))
        : allModels;

      items = [];
      if (config.includeAll && !filterByQuery) {
        items.push({
          value: "",
          label: "全部卡型",
          sub: !selectedVal ? "当前已选" : "清空筛选",
          selected: !selectedVal,
        });
      }
      matched.forEach((model) => {
        const isSelected = Boolean(selectedVal && selectedVal.toLowerCase() === model.toLowerCase());
        items.push({
          value: model,
          label: model,
          sub: isSelected ? (config.toggleUnselect ? "已选 · 再点取消" : "当前已选") : "",
          selected: isSelected,
        });
      });

      if (activeIdx >= items.length) activeIdx = -1;
      if (!items.length) {
        menu.appendChild(node("div", "empty-inline", "未匹配到该卡型"));
        return;
      }

      let selectedBtn = null;
      items.forEach((item, idx) => {
        const classes = ["combobox-option"];
        if (item.selected) classes.push("selected");
        if (idx === activeIdx) classes.push("active");
        const btn = node("button", classes.join(" "));
        btn.type = "button";
        btn.setAttribute("role", "option");
        btn.setAttribute("aria-selected", item.selected ? "true" : "false");
        btn.appendChild(node("span", item.value ? "num" : "", item.label));
        if (item.sub) btn.appendChild(node("span", "combobox-option-sub", item.sub));
        btn.addEventListener("mouseenter", () => {
          if (activeIdx !== -1) {
            activeIdx = -1;
            syncActive();
          }
        });
        btn.addEventListener("mousedown", (ev) => {
          if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        });
        btn.addEventListener("click", (ev) => {
          if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
          const nextVal = config.toggleUnselect && item.value && item.selected ? "" : item.value;
          input.value = nextVal;
          api.close();
          if (typeof config.onSelect === "function") config.onSelect(nextVal);
        });
        if (item.selected && !selectedBtn) selectedBtn = btn;
        menu.appendChild(btn);
      });
      if (selectedBtn && typeof selectedBtn.scrollIntoView === "function") {
        selectedBtn.scrollIntoView({ block: "nearest" });
      }
    };

    const api = {
      isOpen: () => open,
      refresh: () => render(input.value || ""),
      open: (filterText) => {
        closeAllGpuComboboxes(api);
        open = true;
        activeIdx = -1;
        render(filterText !== undefined ? filterText : input.value || "");
        menu.classList.remove("hidden");
        if (box && box.classList) box.classList.add("is-open");
        input.setAttribute("aria-expanded", "true");
        if (toggle) toggle.setAttribute("aria-expanded", "true");
      },
      close: () => {
        open = false;
        activeIdx = -1;
        menu.classList.add("hidden");
        if (box && box.classList) box.classList.remove("is-open");
        input.setAttribute("aria-expanded", "false");
        if (toggle) toggle.setAttribute("aria-expanded", "false");
      },
      toggle: () => {
        if (open) api.close();
        else api.open();
      },
      containsTarget: (target) =>
        Boolean(box && typeof box.contains === "function" && target && box.contains(target)),
    };

    input.addEventListener("click", (ev) => {
      if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
      api.toggle();
    });
    input.addEventListener("input", () => {
      api.open(input.value);
    });
    input.addEventListener("keydown", (ev) => {
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        if (!open) api.open(input.value);
        if (items.length) {
          activeIdx = activeIdx < 0 ? 0 : (activeIdx + 1) % items.length;
          syncActive();
        }
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        if (!open) api.open(input.value);
        if (items.length) {
          activeIdx = activeIdx <= 0 ? items.length - 1 : activeIdx - 1;
          syncActive();
        }
      } else if (ev.key === "Enter") {
        if (open && activeIdx >= 0) {
          ev.preventDefault();
          const chosen = items[activeIdx];
          if (chosen) {
            const nextVal =
              config.toggleUnselect && chosen.value && chosen.selected ? "" : chosen.value;
            input.value = nextVal;
            api.close();
            if (typeof config.onSelect === "function") config.onSelect(nextVal);
          }
          return;
        }
        api.close();
        if (typeof config.onEnter === "function") {
          ev.preventDefault();
          config.onEnter();
        }
      } else if (ev.key === "Escape" && open) {
        ev.preventDefault();
        ev.stopPropagation();
        api.close();
      }
    });

    if (toggle) {
      toggle.addEventListener("click", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        api.toggle();
        if (open && typeof input.focus === "function") input.focus();
      });
    }

    state.gpuComboboxes.push(api);
    return api;
  }

  function renderQuickModelChips() {
    const wrap = el("gpu-quick-chips");
    if (!wrap) return;
    wrap.replaceChildren();

    const freq = new Map();
    for (const offer of state.tickerPool) {
      if (!offer.gpu_model_norm) continue;
      freq.set(offer.gpu_model_norm, (freq.get(offer.gpu_model_norm) || 0) + 1);
    }
    const ordered = Array.from(state.knownModels).sort((a, b) => {
      const diff = (freq.get(b) || 0) - (freq.get(a) || 0);
      return diff !== 0 ? diff : a.localeCompare(b);
    });
    const top = ordered.slice(0, 8);
    if (!top.length) {
      wrap.appendChild(node("span", "panel-hint", "加载后自动汇总"));
      return;
    }
    top.forEach((model) => {
      const active = state.gpuModel.toLowerCase() === model.toLowerCase();
      const btn = node("button", `quick-chip ${active ? "active" : ""}`, model);
      btn.type = "button";
      btn.addEventListener("click", () => {
        const filterInput = el("gpu-filter");
        if (filterInput) {
          filterInput.value = active ? "" : model;
        }
        applyFilters();
      });
      wrap.appendChild(btn);
    });
  }

  function renderActiveFilterTags() {
    const box = el("active-filters");
    if (!box) return;
    box.replaceChildren();
    const tags = [];
    if (state.runtimeMinutes !== 120) {
      tags.push({
        label: `时长 ${formatMinutesShort(state.runtimeMinutes)}`,
        clear: () => {
          el("runtime-input").value = "120";
          applyFilters();
        },
      });
    }
    if (state.gpuModel) {
      tags.push({
        label: `卡型 ${state.gpuModel}`,
        clear: () => {
          el("gpu-filter").value = "";
          applyFilters();
        },
      });
    }
    if (state.gpuCount) {
      tags.push({
        label: `卡数 ${state.gpuCount}`,
        clear: () => {
          el("count-filter").value = "";
          applyFilters();
        },
      });
    }
    if (state.maxCost) {
      tags.push({
        label: `预算 ≤ ¥${state.maxCost}`,
        clear: () => {
          el("max-cost-filter").value = "";
          applyFilters();
        },
      });
    }
    if (state.section && state.section !== "all") {
      tags.push({
        label: state.section === "live" ? "仅实时有货" : "仅参考区",
        clear: () => {
          el("section-filter").value = "all";
          applyFilters();
        },
      });
    }
    if (state.providerFilter) {
      tags.push({
        label: `平台 ${providerLabel(state.providerFilter)}`,
        clear: () => {
          state.providerFilter = "";
          if (state.lastOffersData) renderOffers(state.lastOffersData);
        },
      });
    }

    if (!tags.length) {
      box.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    tags.forEach((t) => {
      const chip = node("span", "active-tag");
      chip.appendChild(node("span", "", t.label));
      const closeBtn = node("button", "active-tag-close", "×");
      closeBtn.type = "button";
      closeBtn.setAttribute("aria-label", `清除筛选 ${t.label}`);
      closeBtn.addEventListener("click", t.clear);
      chip.appendChild(closeBtn);
      box.appendChild(chip);
    });
  }

  /* -------- Notifications & Health Strip -------- */

  function renderNotificationHint(notifications) {
    const hint = el("notify-status-hint");
    const note = el("notify-dnd-note");
    if (!hint) return;
    if (!notifications || typeof notifications !== "object") {
      hint.textContent = "通知状态未知";
      hint.className = "notify-pill";
      if (note) {
        note.textContent = "";
        note.className = "notify-meta hidden";
      }
      return;
    }
    const desktop = notifications.desktop || {};
    const wechat = notifications.wechat || {};
    const isConfigured = (info) =>
      info.configured !== undefined ? Boolean(info.configured) : Boolean(info.enabled);
    const isDegraded = (info) => {
      if (!isConfigured(info)) return false;
      const qStatus = info.queue_status || "";
      const unknownCnt = Number(info.unknown_count) || 0;
      const errorCnt = Number(info.error_count) || 0;
      return (
        qStatus === "degraded" ||
        qStatus === "failed" ||
        info.delivery_state === "degraded" ||
        unknownCnt > 0 ||
        errorCnt > 0
      );
    };
    const describeChannel = (label, info, isDesktop) => {
      if (!isConfigured(info)) {
        return `${label}未配置（${NOTIFY_REASON_LABELS[info.reason] || "未启用"}）`;
      }
      const unknownCnt = Number(info.unknown_count) || 0;
      const errorCnt = Number(info.error_count) || 0;
      const pendingCnt = Number(info.pending_count) || 0;
      if (isDegraded(info)) {
        const counts = [`未决 ${unknownCnt}`, `失败 ${errorCnt}`];
        if (pendingCnt > 0) counts.push(`待发 ${pendingCnt}`);
        return `${label}队列异常（${counts.join(" / ")}）`;
      }
      if (info.last_accepted_at) {
        return `${label}最近${isDesktop ? "系统" : "通道"}受理 ${formatDateTime(info.last_accepted_at, true)}`;
      }
      return `${label}已配置（暂无受理记录）`;
    };

    const desktopOk = isConfigured(desktop);
    const wechatOk = isConfigured(wechat);
    const anyDegraded = isDegraded(desktop) || isDegraded(wechat);

    if (anyDegraded) {
      hint.textContent = "通知队列异常";
      hint.className = "notify-pill err";
    } else if (desktopOk && wechatOk) {
      hint.textContent = "桌面 + 微信已配置";
      hint.className = "notify-pill ready";
    } else if (wechatOk) {
      hint.textContent = "仅微信已配置";
      hint.className = "notify-pill ready";
    } else if (desktopOk) {
      hint.textContent = "仅桌面已配置";
      hint.className = "notify-pill ready";
    } else {
      hint.textContent = "通知未配置";
      hint.className = "notify-pill warn";
    }

    const parts = [];
    if (desktopOk || wechatOk) {
      parts.push(describeChannel("桌面", desktop, true));
      parts.push(describeChannel("微信", wechat, false));
      if (desktopOk) {
        parts.push("横幅可见性未知（如开启系统勿扰可能静默收进通知中心，不影响微信独立发送）");
      }
    } else {
      const reason = NOTIFY_REASON_LABELS[wechat.reason] || "未配置通知通道";
      parts.push(`当前仅在页面实时事件流与顶部提醒条展示命中（${reason}）`);
    }
    const detail = parts.join(" · ");
    hint.title = detail;
    if (note) {
      note.textContent = detail;
      note.className = `notify-meta${anyDegraded ? " is-degraded" : ""}`;
    }
  }

  async function triggerHealthProbe(source, btn) {
    if (!source) return;
    btn.disabled = true;
    btn.textContent = "探测中...";
    try {
      const res = await apiJson("/api/v1/health/probe", {
        method: "POST",
        body: JSON.stringify({ source, credentials_updated: false }),
      });
      await loadAll();
      showToast(`人工探测完成：${res.status || "ok"}${res.version ? ` v${res.version}` : ""}`);
    } catch (err) {
      showToast(`人工探测失败：${err.message}`, "err");
    } finally {
      if (btn.isConnected) {
        btn.disabled = false;
        btn.textContent = "人工探测";
      }
    }
  }

  function readSavedHealthExpanded() {
    try {
      return typeof localStorage !== "undefined" && localStorage.getItem("gpu_radar_health_expanded") === "1";
    } catch {
      return false;
    }
  }

  const HEALTH_PREVIEW_LIMIT = 4;

  function syncHealthCollapse() {
    const grid = el("health-grid");
    const btn = el("health-toggle-btn");
    const extra = Math.max(0, state.healthTotal - HEALTH_PREVIEW_LIMIT);
    if (grid) grid.classList.toggle("collapsed", !state.healthExpanded);
    if (btn) {
      btn.classList.toggle("hidden", state.healthTotal > 0 && extra === 0);
      btn.textContent = state.healthExpanded
        ? "收起 ▴"
        : extra > 0
          ? `展开全部 (+${extra}) ▾`
          : "展开全部 ▾";
      btn.setAttribute("aria-expanded", state.healthExpanded ? "true" : "false");
      btn.title = state.healthExpanded ? "收起多余平台健康卡片" : "展开全部平台健康卡片";
    }
  }

  function updateHealthSummary(providers) {
    const pill = el("health-summary-pill");
    if (!pill) return;
    if (!providers.length) {
      pill.textContent = "未注册平台";
      pill.className = "pill pill-muted num";
      return;
    }
    const counts = { green: 0, yellow: 0, red: 0, gray: 0 };
    providers.forEach((item) => {
      const key = item && item.status in counts ? item.status : "gray";
      counts[key] += 1;
    });
    const total = providers.length;
    const parts = [`${counts.green}/${total} 正常`];
    if (counts.red > 0) parts.push(`${counts.red} 暂停`);
    if (counts.yellow > 0) parts.push(`${counts.yellow} 退避`);
    if (counts.gray > 0) parts.push(`${counts.gray} 待接力`);
    pill.textContent = parts.join(" · ");
    pill.className = `pill num ${
      counts.red > 0 ? "pill-bad" : counts.yellow > 0 ? "pill-warn" : counts.green > 0 ? "pill-ok" : "pill-muted"
    }`;
  }

  function renderHealth(data) {
    renderNotificationHint(data.notifications);
    const modeBadge = el("mode-badge");
    if (modeBadge) {
      const modeText = data.mock ? `${data.mode} · Mock 演练` : `${data.mode} · 实机只读`;
      modeBadge.textContent = modeText;
      modeBadge.className = `pill ${data.mock ? "pill-muted" : "pill-live"}`;
    }

    const grid = el("health-grid");
    if (!grid) return;
    grid.replaceChildren();
    const providers = Array.isArray(data.providers) ? data.providers : [];
    state.healthTotal = providers.length;
    updateHealthSummary(providers);
    syncHealthCollapse();
    if (!providers.length) {
      grid.appendChild(node("div", "empty-inline", "当前未注册任何平台适配器"));
      return;
    }

    const severityOrder = { red: 0, yellow: 1, green: 2, gray: 3 };
    const ordered = providers
      .map((item, idx) => ({ item, idx }))
      .sort((a, b) => {
        const sa = severityOrder[a.item.status] ?? 4;
        const sb = severityOrder[b.item.status] ?? 4;
        return sa !== sb ? sa - sb : a.idx - b.idx;
      })
      .map((entry) => entry.item);

    ordered.forEach((item) => {
      const meta = STATUS_META[item.status] || STATUS_META.gray;
      const card = node(
        "div",
        `health-card ${item.status === "red" ? "is-red" : item.status === "yellow" ? "is-yellow" : ""}`
      );

      const rate =
        item.success_rate_24h !== null && item.success_rate_24h !== undefined
          ? `${(Number(item.success_rate_24h) * 100).toFixed(0)}%`
          : "-";
      const latency = item.latency_p95 !== null && item.latency_p95 !== undefined ? `${item.latency_p95}ms` : "-";
      const age = item.data_age_seconds !== null && item.data_age_seconds !== undefined ? `${item.data_age_seconds}s` : "-";
      card.title = `${item.product} (${item.region}) · 24h成功率 ${rate} · P95 ${latency} · 数据龄 ${age} · 连败 ${item.consecutive_failures} · 鉴权 ${item.auth_status} · ${item.endpoint}`;

      const top = node("div", "health-top");
      const nameWrap = node("span", "health-name-wrap");
      nameWrap.appendChild(node("span", `status-dot ${meta.dot}`));
      nameWrap.appendChild(node("span", "health-name", providerLabel(item.product)));
      top.appendChild(nameWrap);

      if (item.status === "red" && item.source) {
        if (T2_RELAY_PRODUCTS.has(item.product)) {
          const relayBtn = node("button", "btn btn-probe", "接力处理");
          relayBtn.type = "button";
          relayBtn.addEventListener("click", openRelayDrawer);
          top.appendChild(relayBtn);
        } else {
          const probeBtn = node("button", "btn btn-probe", "人工探测");
          probeBtn.type = "button";
          probeBtn.addEventListener("click", () => triggerHealthProbe(item.source, probeBtn));
          top.appendChild(probeBtn);
        }
      } else {
        top.appendChild(node("span", `pill ${meta.cls}`, meta.label));
      }
      card.appendChild(top);

      const metrics = node("div", "health-metrics num");
      metrics.appendChild(node("span", "", latency));
      metrics.appendChild(
        node(
          "span",
          "",
          item.consecutive_failures > 0 ? `连败 ${item.consecutive_failures}` : `${rate} · ${age}`
        )
      );
      card.appendChild(metrics);
      grid.appendChild(card);
    });
  }

  /* -------- Market Pulse Ticker (Real Aggregated Live Offers) -------- */

  function renderMarketTicker(pool) {
    const box = el("market-ticker");
    if (!box) return;
    box.replaceChildren();
    if (!pool.length) {
      box.appendChild(node("div", "empty-inline", "当前实时榜暂无可聚合的在售卡型"));
      return;
    }

    const groups = new Map();
    for (const offer of pool) {
      const model = offer.gpu_model_norm;
      if (!model) continue;
      let entry = groups.get(model);
      if (!entry) {
        entry = { model, count: 0, best: offer };
        groups.set(model, entry);
      }
      entry.count += 1;
      if (compareDecimal(offer.effective_task_cost, entry.best.effective_task_cost) < 0) {
        entry.best = offer;
      }
    }

    const top4 = Array.from(groups.values())
      .sort((a, b) => {
        if (b.count !== a.count) return b.count - a.count;
        return compareDecimal(a.best.effective_task_cost, b.best.effective_task_cost);
      })
      .slice(0, 4);

    top4.forEach((group) => {
      const offer = group.best;
      const isActive = state.gpuModel.toLowerCase() === group.model.toLowerCase();
      const card = node("button", `ticker-card ${isActive ? "active" : ""}`);
      card.type = "button";
      card.addEventListener("click", () => {
        const filterInput = el("gpu-filter");
        if (filterInput) {
          filterInput.value = isActive ? "" : group.model;
        }
        applyFilters();
      });

      const top = node("div", "ticker-top");
      top.appendChild(node("span", "ticker-model", group.model));
      top.appendChild(node("span", "ticker-count num", `${group.count} 条`));
      card.appendChild(top);

      const priceRow = node("div", "ticker-price-row num");
      priceRow.appendChild(node("span", "ticker-unit", unitPrice(offer)));
      priceRow.appendChild(node("span", "ticker-total", formatYuan(offer.effective_task_cost)));
      card.appendChild(priceRow);

      const deal = offer.deal;
      let deltaText = `${providerLabel(offer.provider)} · ${offer.region}`;
      let deltaCls = "ticker-delta";
      if (
        deal &&
        offer.ranked === true &&
        offer.evidence_live !== false &&
        deal.badge_eligible !== false &&
        deal.current_price &&
        deal.weighted_mean
      ) {
        const dev = pctDeviationDecimal(deal.current_price, deal.weighted_mean);
        if (dev && (dev.isLower || dev.isHigher)) {
          deltaText = `${dev.text} 较7日均价`;
          deltaCls += dev.isLower ? " down" : " up";
        }
      }
      card.appendChild(node("div", `${deltaCls} num`, deltaText));
      box.appendChild(card);
    });
  }

  /* -------- Offer Table Cell Builders -------- */

  function buildSpecCell(offer) {
    const td = node("td", "col-spec");
    td.setAttribute("data-label", "GPU 规格");
    td.appendChild(node("div", "cell-main num", `${offer.gpu_model_norm} × ${offer.gpu_count}`));
    const parts = [];
    if (offer.vram_gb) parts.push(`${offer.vram_gb}GB`);
    if (offer.available_count !== null && offer.available_count !== undefined) {
      const unitTxt = COUNT_UNIT_LABELS[offer.count_unit] || offer.count_unit || "";
      parts.push(`余 ${offer.available_count}${unitTxt}`);
    }
    if (offer.same_host === true && offer.gpu_count > 1) parts.push("同机");
    if (parts.length) {
      td.appendChild(node("div", "cell-sub num", parts.join(" · ")));
    }
    return td;
  }

  function buildProviderLogo(provider, compact = false) {
    const box = node("span", `provider-logo-box${compact ? " is-compact" : ""}`);
    box.setAttribute("aria-hidden", "true");
    const logoUrl = PROVIDER_LOGOS[provider];
    const fallbackChar = providerLabel(provider).slice(0, 1).toUpperCase() || "?";
    if (logoUrl) {
      const img = document.createElement("img");
      img.className = "provider-logo-img";
      img.src = logoUrl;
      img.alt = "";
      img.loading = "lazy";
      img.decoding = "async";
      img.addEventListener("error", () => {
        box.replaceChildren(node("span", "provider-logo-fallback", fallbackChar));
      });
      box.appendChild(img);
    } else {
      box.appendChild(node("span", "provider-logo-fallback", fallbackChar));
    }
    return box;
  }

  function buildProviderCell(offer, showExpandHint = false) {
    const td = node("td", "col-provider");
    td.setAttribute("data-label", "平台 / 区域");
    const deadline = expiry(offer);
    const rem = formatRemaining(Number.isFinite(deadline) ? deadline : null);
    const wrap = node("div", "provider-cell-wrap");
    if (showExpandHint) {
      const chevron = node("span", "row-expand-chevron", "▸");
      chevron.setAttribute("aria-hidden", "true");
      wrap.appendChild(chevron);
    }
    wrap.appendChild(buildProviderLogo(offer.provider, !showExpandHint));
    const textWrap = node("div", "provider-cell-text");
    textWrap.appendChild(node("div", "cell-main", `${providerLabel(offer.provider)} · ${offer.region}`));
    textWrap.appendChild(node("div", "cell-sub num", rem));
    wrap.appendChild(textWrap);
    td.appendChild(wrap);
    td.title = `${offer.product} · v${offer.version} · ${rem}（点击展开完整数据）`;
    return td;
  }

  function buildEvidenceCell(offer, showAvailabilitySub = false) {
    const td = node("td", "col-evidence align-center");
    td.setAttribute("data-label", "三维证据");
    const row = node("div", "tag-row");
    row.appendChild(node("span", `tag num ${["S2", "S3", "S4"].includes(offer.stock_level) ? "tag-ok" : "tag-warn"}`, offer.stock_level));
    row.appendChild(node("span", `tag num ${["P2", "P3"].includes(offer.price_level) ? "tag-ok" : "tag-warn"}`, offer.price_level));
    td.appendChild(row);
    const modeCode = offer.access_mode || "PUBLIC";
    const modeLabel = ACCESS_MODE_LABELS[modeCode] || modeCode;
    td.title = `${modeCode} / ${offer.stock_level} / ${offer.price_level}`;
    if (showAvailabilitySub) {
      const availText =
        offer.availability === "available"
          ? "确认有货"
          : offer.availability === "unavailable"
            ? "暂无余量"
            : "状态未知";
      const subText = modeCode !== "PUBLIC" ? `${availText} · ${modeLabel}` : availText;
      td.appendChild(node("div", "cell-sub", subText));
    } else {
      td.appendChild(node("div", "cell-sub", modeLabel));
    }
    return td;
  }

  function buildDealMeta(...parts) {
    const meta = node("div", "deal-meta num");
    parts.filter(Boolean).forEach((text) => {
      meta.appendChild(node("span", "deal-meta-part", text));
    });
    return meta;
  }

  function buildPricePositionBar(deal) {
    const cur = Number(deal.current_price);
    const mean = Number(deal.weighted_mean);
    const p20 = deal.p20 !== null && deal.p20 !== undefined ? Number(deal.p20) : null;
    if (!Number.isFinite(cur) || !Number.isFinite(mean) || mean <= 0) return null;
    const pts = [cur, mean];
    if (p20 !== null && Number.isFinite(p20)) pts.push(p20);
    const lo = Math.min(...pts) * 0.92;
    const hi = Math.max(...pts) * 1.08;
    const span = Math.max(1e-9, hi - lo);
    const pct = (v) => `${Math.max(2, Math.min(98, ((v - lo) / span) * 100)).toFixed(1)}%`;

    const bar = node("div", "pos-bar");
    if (p20 !== null && Number.isFinite(p20)) {
      const p20Fill = node("span", "pos-bar-p20");
      p20Fill.style.width = pct(p20);
      bar.appendChild(p20Fill);
    }
    const meanTick = node("span", "pos-bar-mean");
    meanTick.style.left = pct(mean);
    bar.appendChild(meanTick);

    const curDot = node("span", `pos-bar-cur ${deal.is_good_deal ? "is-good" : ""}`);
    curDot.style.left = pct(cur);
    bar.appendChild(curDot);
    return bar;
  }

  function dealScopeNote(offer) {
    if (offer.price_basis === "package") return "每套餐";
    if (offer.gpu_count > 1) return "整配置/时";
    if (offer.price_basis === "per_machine") return "整机/时";
    return "";
  }

  function dealUnitLabel(offer, deal) {
    if (offer.price_basis === "package" || deal?.price_unit === "cny_per_package") {
      return "每套餐";
    }
    if (offer.gpu_count > 1) return `整配置(${offer.gpu_count}卡)/小时`;
    if (offer.price_basis === "per_machine") return "整机/小时";
    return "单卡/小时";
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
    const scopeNote = dealScopeNote(offer);
    const unitLabel = dealUnitLabel(offer, deal);
    const queryCovText = formatCoverageDisplay(
      deal.query_coverage,
      deal.query_coverage_ok,
      reasons.includes("low_query_coverage")
    );

    const badgeRow = node("div", "deal-badge-row");
    const dev =
      badgeAllowed && deal.current_price && deal.weighted_mean
        ? pctDeviationDecimal(deal.current_price, deal.weighted_mean)
        : null;

    if (badgeAllowed && deal.is_good_deal) {
      badgeRow.appendChild(node("span", "deal-badge deal-badge-good", "近 7 天好价"));
      if (scopeNote) badgeRow.appendChild(node("span", "deal-scope-tag", scopeNote));
      if (dev && dev.isLower) {
        badgeRow.appendChild(node("span", "deal-delta deal-delta-good num", dev.text));
      }
      box.appendChild(badgeRow);
      const posBar = buildPricePositionBar(deal);
      if (posBar) box.appendChild(posBar);
      box.title = `口径 ${unitLabel} · P20 ${formatYuan(deal.p20)} · 7日均价 ${formatYuan(deal.weighted_mean)} · 覆盖 ${queryCovText}`;
      return box;
    }

    if (badgeAllowed && reasons.length === 1 && reasons[0] === "constant_price") {
      badgeRow.appendChild(node("span", "deal-badge deal-badge-neutral", "7 天恒价"));
      if (scopeNote) badgeRow.appendChild(node("span", "deal-scope-tag", scopeNote));
      box.appendChild(badgeRow);
      box.title = `口径 ${unitLabel} · 7日均价 ${formatYuan(deal.weighted_mean)} · 覆盖 ${queryCovText}`;
      return box;
    }

    if (badgeAllowed && reasons.length === 1 && reasons[0] === "above_p20") {
      badgeRow.appendChild(node("span", "deal-badge deal-badge-neutral", "高于 P20"));
      if (scopeNote) badgeRow.appendChild(node("span", "deal-scope-tag", scopeNote));
      if (dev && (dev.isLower || dev.isHigher)) {
        badgeRow.appendChild(
          node("span", `deal-delta ${dev.isLower ? "deal-delta-good" : "deal-delta-warn"} num`, dev.text)
        );
      }
      box.appendChild(badgeRow);
      const posBar = buildPricePositionBar(deal);
      if (posBar) box.appendChild(posBar);
      box.title = `口径 ${unitLabel} · P20 ${formatYuan(deal.p20)} · 7日均价 ${formatYuan(deal.weighted_mean)}`;
      return box;
    }

    if (deal.weighted_mean !== null && deal.weighted_mean !== undefined) {
      const label = badgeAllowed ? `7日均 ${formatYuan(deal.weighted_mean)}` : "基础价参考";
      badgeRow.appendChild(node("span", "deal-badge deal-badge-muted num", label));
      if (scopeNote) badgeRow.appendChild(node("span", "deal-scope-tag", scopeNote));
      box.appendChild(badgeRow);
      box.title = `口径 ${unitLabel} · 7日均价 ${formatYuan(deal.weighted_mean)} · 查询覆盖率 ${queryCovText}`;
      return box;
    }

    box.title = `口径 ${unitLabel} · 暂无历史 · 查询覆盖率 ${queryCovText}`;
    return null;
  }

  function buildLinkCell(offer, label = "去平台") {
    const td = node("td", "col-actions align-center");
    td.setAttribute("data-label", "操作");
    const stack = node("div", "action-stack");
    if (offer.source && offer.config_hash) {
      const trendBtn = node("button", "trend-trigger", "价格趋势");
      trendBtn.type = "button";
      trendBtn.addEventListener("click", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        openTrend(offer);
      });
      stack.appendChild(trendBtn);
    }
    const safeUrl = safeHttpsUrl(offer.deep_link);
    if (safeUrl) {
      const a = node("a", "link-btn", label);
      a.href = safeUrl;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.addEventListener("click", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
      });
      stack.appendChild(a);
    } else if (!stack.childElementCount) {
      stack.appendChild(node("span", "cell-sub", "-"));
    }
    td.appendChild(stack);
    return td;
  }

  /* -------- Hardware Inspection Inline Drawer (100% Real API Fields) -------- */

  function buildDetailGroup(title, pairs) {
    const grp = node("div", "detail-group");
    grp.appendChild(node("div", "detail-group-title", title));
    pairs.forEach(([k, v, isNum]) => {
      const kv = node("div", "detail-kv");
      kv.appendChild(node("span", "detail-k", k));
      if (v && typeof v === "object" && "tagName" in v) {
        const valWrap = node("span", `detail-v detail-v-inline ${isNum ? "num" : ""}`);
        valWrap.appendChild(v);
        kv.appendChild(valWrap);
      } else {
        kv.appendChild(node("span", `detail-v ${isNum ? "num" : ""}`, v));
      }
      grp.appendChild(kv);
    });
    return grp;
  }

  function formatExtraCostsSummary(extra) {
    if (!extra || typeof extra !== "object") return "无附加披露";
    const parts = [];
    for (const [key, label] of Object.entries(EXTRA_ITEM_LABELS)) {
      if (extra[key] !== null && extra[key] !== undefined) {
        parts.push(`${label} ${formatYuan(extra[key])}`);
      }
    }
    if (Array.isArray(extra.included_items) && extra.included_items.length) {
      parts.push(`已含: ${extra.included_items.map((x) => EXTRA_ITEM_LABELS[x] || x).join("/")}`);
    }
    if (Array.isArray(extra.excluded_items) && extra.excluded_items.length) {
      parts.push(`未计入: ${extra.excluded_items.map((x) => EXTRA_ITEM_LABELS[x] || x).join("/")}`);
    }
    return parts.join(" · ") || "按基准规则计费";
  }

  function buildDetailRow(offer, colSpan, options = {}) {
    const { rankIndex = null, allowCompare = false, parentRow = null } = options;
    const tr = node("tr", "detail-row");
    const td = document.createElement("td");
    td.colSpan = colSpan;

    const drawer = node("div", "detail-drawer");
    const grid = node("div", "detail-grid");

    const deal = offer.deal && typeof offer.deal === "object" ? offer.deal : null;
    const detailDealEl = buildDealInline(offer, Boolean(offer.ranked && offer.evidence_live !== false));
    const unitLine =
      offer.billing_type === "spot" ? `${unitPrice(offer)} · 抢占式` : unitPrice(offer);
    const perGbHour = perGbVramHourlyDecimal(offer);
    const pricingPairs = [
      ["基础单价", unitLine, true],
      [
        "本次预计总价",
        offer.effective_task_cost !== null && offer.effective_task_cost !== undefined
          ? `${formatYuan(offer.effective_task_cost, offer.currency)}${offer.billed_minutes ? ` (计 ${offer.billed_minutes}m)` : ""}`
          : "估价不完整",
        true,
      ],
      ["每 GB 显存时价", perGbHour ? `${formatYuan(perGbHour, offer.currency)}/GB·时` : "不适用", true],
      [
        "7 日均价 / P20",
        deal && (deal.weighted_mean || deal.p20)
          ? `${deal.weighted_mean ? formatYuan(deal.weighted_mean) : "-"} / ${deal.p20 ? formatYuan(deal.p20) : "-"}`
          : "暂无历史",
        true,
      ],
      ["7 日定位", detailDealEl || "暂无定位样本", false],
      [
        "计费步长 / 准备耗时",
        `${offer.billing_granularity || 1} 分钟 · 准备 ${offer.setup_time_estimate || 0} 分钟`,
        true,
      ],
      [
        "计费方式 / 最低限制",
        `${offer.billing_type || "-"} / ${offer.price_basis || "-"}${offer.minimum_duration ? ` · 起步 ${offer.minimum_duration}m` : ""}${offer.minimum_charge !== null && offer.minimum_charge !== undefined ? ` · 低消 ${formatYuan(offer.minimum_charge, offer.currency)}` : ""}`,
        true,
      ],
    ];
    grid.appendChild(buildDetailGroup("单价、7 日定位与计费性价比", pricingPairs));

    const totalVram = offer.vram_gb ? `${offer.vram_gb}GB × ${offer.gpu_count} = ${offer.vram_gb * offer.gpu_count}GB` : "未披露";
    grid.appendChild(
      buildDetailGroup("硬件与运行环境（接口实报）", [
        ["GPU / 显存", totalVram, true],
        ["CPU 规格", offer.cpu || "未披露", true],
        ["内存 (RAM)", offer.ram_gb ? `${offer.ram_gb} GB` : "未披露", true],
        ["磁盘容量", offer.disk_gb !== null && offer.disk_gb !== undefined ? `${offer.disk_gb} GB` : "未披露", true],
        ["驱动版本", offer.driver || "未披露", true],
        ["预置镜像", offer.image || "未披露", false],
      ])
    );

    const availCountStr =
      offer.available_count !== null && offer.available_count !== undefined
        ? `${offer.available_count} ${COUNT_UNIT_LABELS[offer.count_unit] || offer.count_unit || ""}`.trim()
        : "未报具体数";
    grid.appendChild(
      buildDetailGroup("机房区位与附加说明", [
        ["平台 / 产品", `${providerLabel(offer.provider)} / ${offer.product}`, false],
        ["机房区域 / 可用区", offer.zone ? `${offer.region} · ${offer.zone}` : offer.region, false],
        ["实时余量 / 同机", `${availCountStr}${offer.same_host === true ? " · 同机多卡" : ""}`, true],
        ["磁盘 / 费用备注", offer.disk_note || "无备注", false],
        ["附加费用项", formatExtraCostsSummary(offer.extra_costs), false],
      ])
    );

    const modeCode = offer.access_mode || "PUBLIC";
    const modeLabel = ACCESS_MODE_LABELS[modeCode] || modeCode;
    const evidenceTags = node("span", "detail-v-inline");
    evidenceTags.appendChild(
      node(
        "span",
        `tag num ${["S2", "S3", "S4"].includes(offer.stock_level) ? "tag-ok" : "tag-warn"}`,
        offer.stock_level
      )
    );
    evidenceTags.appendChild(
      node("span", `tag num ${["P2", "P3"].includes(offer.price_level) ? "tag-ok" : "tag-warn"}`, offer.price_level)
    );
    evidenceTags.appendChild(node("span", "tag", modeLabel));

    const evidencePairs = [
      ["三维证据", evidenceTags, false],
      ["访问模式", `${modeLabel} (${modeCode})`, true],
      ...(rankIndex !== null ? [["实时榜排名", `#${rankIndex}`, true]] : []),
      ["快照版本", `v${offer.version}`, true],
      ["抓取时间", formatDateTime(offer.fetched_at), true],
      ["库存 / 价格有效期", `${formatDateTime(offer.stock_expires_at, true)} / ${formatDateTime(offer.price_expires_at, true)}`, true],
    ];
    grid.appendChild(buildDetailGroup("三维证据与快照时效", evidencePairs));

    drawer.appendChild(grid);

    const actions = node("div", "detail-actions");
    actions.appendChild(
      node("span", "detail-hash num", `offer_id: ${offer.offer_id} · config_hash: ${offer.config_hash}`)
    );
    const btnRow = node("div", "detail-btn-row");
    if (allowCompare) {
      const cmpLabel = node("label", "detail-compare-toggle");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "row-check";
      cb.checked = state.compareMap.has(offerKey(offer));
      cb.setAttribute("aria-label", `选择对比 ${offerDisplayTitle(offer)}`);
      cb.addEventListener("change", (ev) => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        const ok = toggleCompareSelection(offer, cb.checked);
        if (!ok) {
          cb.checked = false;
        } else if (parentRow && parentRow.classList) {
          parentRow.classList.toggle("is-selected", cb.checked);
        }
      });
      cmpLabel.appendChild(cb);
      cmpLabel.appendChild(node("span", "", "加入深度对比"));
      btnRow.appendChild(cmpLabel);
    }
    if (offer.source && offer.config_hash) {
      const tBtn = node("button", "btn btn-secondary btn-xs", "打开 SVG 价格趋势");
      tBtn.type = "button";
      tBtn.addEventListener("click", () => openTrend(offer));
      btnRow.appendChild(tBtn);
    }
    const safeUrl = safeHttpsUrl(offer.deep_link);
    if (safeUrl) {
      const link = node("a", "link-btn", "前往平台直达核验");
      link.href = safeUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      btnRow.appendChild(link);
    }
    actions.appendChild(btnRow);
    drawer.appendChild(actions);

    td.appendChild(drawer);
    tr.appendChild(td);
    return tr;
  }

  /* -------- Comparison Dock & Side-by-Side Drawer -------- */

  function toggleCompareSelection(offer, checked) {
    const key = offerKey(offer);
    if (checked) {
      if (!state.compareMap.has(key)) {
        if (state.compareOrder.length >= MAX_COMPARE_ITEMS) {
          showToast(`最多同时深度对比 ${MAX_COMPARE_ITEMS} 条报价，请先取消一项`, "err");
          return false;
        }
        state.compareOrder.push(key);
      }
      state.compareMap.set(key, offer);
    } else {
      state.compareMap.delete(key);
      state.compareOrder = state.compareOrder.filter((k) => k !== key);
    }
    renderCompareDock();
    return true;
  }

  function syncCompareSelections(liveOffers, options = {}) {
    const { clearAll = false, runtimeMinutes = state.runtimeMinutes, unfiltered = false } = options;
    if (clearAll) {
      state.compareOrder = [];
      state.compareMap.clear();
      state.compareRuntimeMinutes = runtimeMinutes;
      renderCompareDock();
      if (state.compareOpen) closeCompareDrawer();
      return;
    }
    const runtimeChanged = state.compareRuntimeMinutes !== runtimeMinutes;
    state.compareRuntimeMinutes = runtimeMinutes;
    const freshByKey = new Map();
    for (const offer of liveOffers) {
      freshByKey.set(offerKey(offer), offer);
    }
    const now = Date.now();
    const nextOrder = [];
    for (const key of state.compareOrder) {
      if (freshByKey.has(key)) {
        state.compareMap.set(key, freshByKey.get(key));
        nextOrder.push(key);
      } else if (unfiltered || runtimeChanged) {
        // Under unfiltered full refresh or runtime change, any absent offer is stale/removed.
        state.compareMap.delete(key);
      } else {
        const existing = state.compareMap.get(key);
        if (existing && expiry(existing) > now) {
          nextOrder.push(key);
        } else {
          state.compareMap.delete(key);
        }
      }
    }
    state.compareOrder = nextOrder;
    renderCompareDock();
    if (state.compareOpen) {
      if (state.compareOrder.length < 2) {
        closeCompareDrawer();
      } else {
        renderCompareDrawer();
      }
    }
  }

  function renderCompareDock() {
    const dock = el("compare-dock");
    const countEl = el("compare-count");
    const chipsEl = el("compare-chips");
    const openBtn = el("compare-open-btn");
    if (!dock || !countEl || !chipsEl || !openBtn) return;

    const count = state.compareOrder.length;
    countEl.textContent = String(count);
    openBtn.disabled = count < 2;

    if (count < 2) {
      dock.classList.add("hidden");
      chipsEl.replaceChildren();
      return;
    }

    dock.classList.remove("hidden");
    chipsEl.replaceChildren();
    state.compareOrder.forEach((key) => {
      const offer = state.compareMap.get(key);
      if (!offer) return;
      const chip = node("span", "compare-chip");
      chip.appendChild(
        node("span", "", `${providerLabel(offer.provider)} · ${offer.gpu_model_norm}×${offer.gpu_count}`)
      );
      chip.appendChild(node("strong", "num", formatYuan(offer.effective_task_cost)));
      const rmBtn = node("button", "active-tag-close", "×");
      rmBtn.type = "button";
      rmBtn.setAttribute("aria-label", "移出对比");
      rmBtn.addEventListener("click", () => {
        toggleCompareSelection(offer, false);
        if (state.lastOffersData) renderOffers(state.lastOffersData);
      });
      chip.appendChild(rmBtn);
      chipsEl.appendChild(chip);
    });
  }

  function openCompareDrawer() {
    if (state.compareOrder.length < 2) return;
    state.compareOpen = true;
    renderCompareDrawer();
    const drawer = el("compare-drawer");
    if (drawer) drawer.classList.remove("hidden");
  }

  function closeCompareDrawer() {
    state.compareOpen = false;
    const drawer = el("compare-drawer");
    if (drawer) drawer.classList.add("hidden");
  }

  function renderCompareDrawer() {
    const body = el("compare-body");
    const sub = el("compare-drawer-sub");
    if (!body) return;
    body.replaceChildren();
    const items = state.compareOrder.map((k) => state.compareMap.get(k)).filter(Boolean);
    if (items.length < 2) {
      body.appendChild(node("div", "empty-inline", "请至少选择 2 条实时报价进行对比"));
      return;
    }
    if (sub) {
      sub.textContent = `当前对比 ${items.length} 条报价 · 预计时长 ${state.runtimeMinutes} 分钟 · 全部采用精确十进制计算`;
    }

    const findBestMin = (vals) => {
      let best = null;
      for (const v of vals) {
        if (v === null || v === undefined) continue;
        if (best === null || compareDecimal(v, best) < 0) best = v;
      }
      return best;
    };

    const taskCosts = items.map((o) => o.effective_task_cost);
    const bestTaskCost = findBestMin(taskCosts);
    const gpuHourlies = items.map((o) => perGpuHourlyDecimal(o));
    const bestGpuHourly = findBestMin(gpuHourlies);
    const gbHourlies = items.map((o) => perGbVramHourlyDecimal(o));
    const bestGbHourly = findBestMin(gbHourlies);
    const gbTaskCosts = items.map((o) => perGbTaskCostDecimal(o));
    const bestGbTask = findBestMin(gbTaskCosts);
    const totalVrams = items.map((o) => (o.vram_gb ? o.vram_gb * o.gpu_count : null));
    const maxVram = totalVrams.reduce((acc, v) => (v !== null && (acc === null || v > acc) ? v : acc), null);

    const table = node("table", "compare-table");
    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    headRow.appendChild(node("th", "compare-metric-col", "对比维度"));
    items.forEach((offer) => {
      const th = document.createElement("th");
      th.appendChild(node("div", "cell-main", `${providerLabel(offer.provider)} · ${offer.region}`));
      th.appendChild(node("div", "cell-sub num", `${offer.gpu_model_norm} × ${offer.gpu_count}`));
      headRow.appendChild(th);
    });
    thead.appendChild(headRow);
    table.appendChild(thead);

    const tbody = document.createElement("tbody");

    const addMetricRow = (label, cells) => {
      const tr = document.createElement("tr");
      tr.appendChild(node("td", "compare-metric-col", label));
      cells.forEach(({ main, subText, best, isNum }) => {
        const td = node("td", `${best ? "compare-best" : ""} ${isNum ? "num" : ""}`);
        td.appendChild(node("div", "", main));
        if (subText) td.appendChild(node("span", "compare-diff num", subText));
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    };

    addMetricRow(
      `本次任务总价 (${state.runtimeMinutes}m)`,
      items.map((o, idx) => {
        const val = taskCosts[idx];
        const isBest = val !== null && bestTaskCost !== null && compareDecimal(val, bestTaskCost) === 0;
        let diffText = isBest ? "本组最低" : "";
        if (!isBest && val !== null && bestTaskCost !== null) {
          const d = subDecimal(val, bestTaskCost);
          if (d !== null) diffText = `+${formatCompactYuan(d, o.currency)}`;
        }
        return { main: formatYuan(val, o.currency), subText: diffText, best: isBest, isNum: true };
      })
    );

    addMetricRow(
      "单卡小时价",
      items.map((o, idx) => {
        const val = gpuHourlies[idx];
        if (!val) {
          return { main: unitPrice(o), subText: "套餐口径不折算", best: false, isNum: true };
        }
        const isBest = bestGpuHourly !== null && compareDecimal(val, bestGpuHourly) === 0;
        let diffText = isBest ? "本组最低" : "";
        if (!isBest && bestGpuHourly !== null) {
          const d = subDecimal(val, bestGpuHourly);
          if (d !== null) diffText = `+${formatCompactYuan(d, o.currency)}/卡时`;
        }
        return { main: `${formatYuan(val, o.currency)}/卡时`, subText: diffText, best: isBest, isNum: true };
      })
    );

    addMetricRow(
      "每 GB 显存时价",
      items.map((o, idx) => {
        const val = gbHourlies[idx];
        if (!val) return { main: "-", subText: "显存或小时价缺失", best: false, isNum: true };
        const isBest = bestGbHourly !== null && compareDecimal(val, bestGbHourly) === 0;
        return {
          main: `${formatYuan(val, o.currency)}/GB·时`,
          subText: isBest ? "显存单价最优" : "",
          best: isBest,
          isNum: true,
        };
      })
    );

    addMetricRow(
      "每 GB 显存任务成本",
      items.map((o, idx) => {
        const val = gbTaskCosts[idx];
        if (!val) return { main: "-", subText: "", best: false, isNum: true };
        const isBest = bestGbTask !== null && compareDecimal(val, bestGbTask) === 0;
        return {
          main: `${formatYuan(val, o.currency)}/GB`,
          subText: isBest ? "任务性价比最优" : "",
          best: isBest,
          isNum: true,
        };
      })
    );

    addMetricRow(
      "总显存容量",
      items.map((o, idx) => {
        const v = totalVrams[idx];
        const isBest = v !== null && maxVram !== null && v === maxVram;
        return {
          main: v !== null ? `${v} GB` : "未披露",
          subText: o.vram_gb ? `单卡 ${o.vram_gb}GB × ${o.gpu_count}` : "",
          best: isBest,
          isNum: true,
        };
      })
    );

    addMetricRow(
      "近 7 天好价定位",
      items.map((o) => {
        const d = o.deal;
        if (!d || d.badge_eligible === false) return { main: "无好价资格", subText: "", best: false, isNum: false };
        const dev = d.current_price && d.weighted_mean ? pctDeviationDecimal(d.current_price, d.weighted_mean) : null;
        return {
          main: d.is_good_deal ? "近 7 天好价" : "常规区间",
          subText: dev ? `${dev.text} 较均价 ${formatYuan(d.weighted_mean)}` : `覆盖 ${formatPercent(d.query_coverage)}`,
          best: Boolean(d.is_good_deal),
          isNum: true,
        };
      })
    );

    addMetricRow(
      "计费步长 / 准备耗时",
      items.map((o) => ({
        main: `${o.billing_granularity}m 步长 · 计费 ${o.billed_minutes}m`,
        subText: `准备 ${o.setup_time_estimate || 0}m · ${o.disk_note || o.estimate_status}`,
        best: false,
        isNum: true,
      }))
    );

    addMetricRow(
      "CPU / 内存 / 磁盘",
      items.map((o) => ({
        main: `${o.cpu || "未披露"}`,
        subText: `内存 ${o.ram_gb ? o.ram_gb + "GB" : "未披露"} · 磁盘 ${o.disk_gb != null ? o.disk_gb + "GB" : "未披露"}`,
        best: false,
        isNum: true,
      }))
    );

    addMetricRow(
      "三维证据",
      items.map((o) => ({
        main: `${o.access_mode} / ${o.stock_level} / ${o.price_level}`,
        subText: formatRemaining(Number.isFinite(expiry(o)) ? expiry(o) : null),
        best: false,
        isNum: true,
      }))
    );

    table.appendChild(tbody);
    body.appendChild(table);
  }

  /* -------- Sorting & Rendering Offers -------- */

  function sortLiveOffers(items) {
    const list = items.slice();
    const dir = state.sortDir === "desc" ? -1 : 1;

    const compareNullable = (aVal, bVal, cmpFn) => {
      if (aVal === null && bVal === null) return 0;
      if (aVal === null) return 1;
      if (bVal === null) return -1;
      return cmpFn(aVal, bVal) * dir;
    };

    list.sort((a, b) => {
      if (state.sortKey === "cost") {
        return compareNullable(a.effective_task_cost, b.effective_task_cost, compareDecimal);
      }
      if (state.sortKey === "unit_price") {
        const pa = perGpuHourlyDecimal(a) || (a.package_terms ? a.package_terms.package_price : null);
        const pb = perGpuHourlyDecimal(b) || (b.package_terms ? b.package_terms.package_price : null);
        return compareNullable(pa, pb, compareDecimal);
      }
      if (state.sortKey === "vram") {
        const va = a.vram_gb ? a.vram_gb * a.gpu_count : null;
        const vb = b.vram_gb ? b.vram_gb * b.gpu_count : null;
        return compareNullable(va, vb, (x, y) => (x < y ? -1 : x > y ? 1 : 0));
      }
      if (state.sortKey === "value") {
        const ga = perGbVramHourlyDecimal(a);
        const gb = perGbVramHourlyDecimal(b);
        return compareNullable(ga, gb, compareDecimal);
      }
      return 0;
    });
    return list;
  }

  function syncSortHeaders() {
    document.querySelectorAll(".sort-btn").forEach((btn) => {
      const key = btn.dataset.sortKey;
      const isActive = key === state.sortKey;
      btn.classList.toggle("active", isActive);
      btn.classList.toggle("asc", isActive && state.sortDir === "asc");
      btn.classList.toggle("desc", isActive && state.sortDir === "desc");
    });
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

  function nextTableRenderSeq(tbody) {
    const next = (state.tableRenderSeq.get(tbody) || 0) + 1;
    state.tableRenderSeq.set(tbody, next);
    return next;
  }

  function renderRowsBatched(tbody, items, buildRow, emptyText, colSpan, generation, onEmptyRelax) {
    const renderSeq = nextTableRenderSeq(tbody);
    tbody.replaceChildren();
    if (!items.length) {
      const tr = document.createElement("tr");
      const td = node("td", "empty-cell");
      td.colSpan = colSpan;
      if (onEmptyRelax) {
        const box = node("div", "empty-state-box");
        box.appendChild(node("span", "empty-state-title", emptyText));
        const relaxBtn = node("button", "btn btn-secondary btn-xs", "一键放宽条件");
        relaxBtn.type = "button";
        relaxBtn.addEventListener("click", onEmptyRelax);
        box.appendChild(relaxBtn);
        td.appendChild(box);
      } else {
        td.textContent = emptyText;
      }
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    let offset = 0;
    const appendChunk = () => {
      if (
        generation !== state.generation.offers ||
        state.tableRenderSeq.get(tbody) !== renderSeq
      ) {
        return;
      }
      const end = Math.min(offset + RENDER_BATCH_SIZE, items.length);
      const container =
        typeof document.createDocumentFragment === "function"
          ? document.createDocumentFragment()
          : tbody;
      for (let idx = offset; idx < end; idx++) {
        const built = buildRow(items[idx], idx);
        if (Array.isArray(built)) {
          built.forEach((row) => container.appendChild(row));
        } else {
          container.appendChild(built);
        }
      }
      if (container !== tbody) tbody.appendChild(container);
      offset = end;
      if (offset < items.length) {
        window.setTimeout(appendChunk, 0);
      }
    };
    appendChunk();
  }

  function attachRowToggle(tr, offer, colSpan, detailOptions = {}) {
    const key = offerKey(offer);
    const opts = { ...detailOptions, parentRow: tr };
    tr.classList.add("offer-row");
    if (state.expandedKeys.has(key)) tr.classList.add("is-expanded");

    tr.addEventListener("click", (ev) => {
      const target = ev && ev.target;
      if (target && target.tagName && ["BUTTON", "A", "INPUT", "LABEL"].includes(target.tagName)) {
        return;
      }
      if (state.expandedKeys.has(key)) {
        state.expandedKeys.delete(key);
        tr.classList.remove("is-expanded");
        const next = tr.nextElementSibling;
        if (next && next.classList && next.classList.contains("detail-row")) {
          next.remove();
        }
      } else {
        state.expandedKeys.add(key);
        tr.classList.add("is-expanded");
        const detail = buildDetailRow(offer, colSpan, opts);
        if (typeof tr.after === "function") {
          tr.after(detail);
        } else if (tr.parentNode && typeof tr.parentNode.insertBefore === "function") {
          tr.parentNode.insertBefore(detail, tr.nextSibling);
        }
      }
    });

    if (state.expandedKeys.has(key)) {
      return [tr, buildDetailRow(offer, colSpan, opts)];
    }
    return tr;
  }

  function renderOffers(data) {
    window.clearTimeout(state.expiryTimer);
    state.lastOffersData = data;
    const renderGen = state.generation.offers;
    const now = Date.now();
    const fresh = item => expiry(item) > now;
    const hasLivePayload = Array.isArray(data && data.live);
    const runtimeMinutes = (data && data.runtime_minutes) || state.runtimeMinutes;
    const rawLive = hasLivePayload ? data.live.filter(fresh) : [];
    const rawUnranked = Array.isArray(data && data.unranked) ? data.unranked.filter(fresh) : [];
    const rawReference = Array.isArray(data && data.reference) ? data.reference : [];

    const matchProvider = (item) => !state.providerFilter || item.provider === state.providerFilter;
    const liveUnsorted = rawLive.filter(matchProvider);
    const live = sortLiveOffers(liveUnsorted);
    const unranked = rawUnranked.filter(matchProvider);
    const reference = rawReference.filter(matchProvider);

    const unfiltered = !state.gpuModel && !state.gpuCount && !state.maxCost && state.section === "all";
    if (!hasLivePayload) {
      // Disconnected or failed load: immediately withdraw stale ticker & compare prices.
      state.tickerPool = [];
      state.tickerRuntimeMinutes = runtimeMinutes;
    } else if (unfiltered) {
      state.knownModels = new Set();
      state.knownProviders = new Set();
      state.tickerPool = rawLive.slice();
      state.tickerRuntimeMinutes = runtimeMinutes;
    } else if (state.tickerRuntimeMinutes !== runtimeMinutes) {
      state.tickerPool = rawLive.slice();
      state.tickerRuntimeMinutes = runtimeMinutes;
    } else {
      state.tickerPool = state.tickerPool.filter(fresh);
      if (!state.tickerPool.length && rawLive.length) {
        state.tickerPool = rawLive.slice();
      }
    }

    syncCompareSelections(rawLive, {
      clearAll: !hasLivePayload,
      runtimeMinutes,
      unfiltered: unfiltered && !state.providerFilter,
    });

    const expiryPool = [
      ...rawLive,
      ...rawUnranked,
      ...state.tickerPool,
      ...Array.from(state.compareMap.values()),
    ];
    const soonest = Math.min(...expiryPool.map(expiry));
    if (Number.isFinite(soonest)) {
      state.expiryTimer = window.setTimeout(() => {
        renderOffers(data);
        scheduleReload();
      }, Math.max(0, Math.min(2147483647, soonest - now)));
    }
    for (const item of [...rawLive, ...rawUnranked, ...rawReference]) {
      if (item.provider) state.knownProviders.add(item.provider);
      if (state.knownModels.size < MAX_KNOWN_MODELS && item.gpu_model_norm) {
        state.knownModels.add(item.gpu_model_norm);
      }
    }
    updateDatalist();
    renderQuickModelChips();
    renderActiveFilterTags();
    syncStickySidebarOffset();
    renderMarketTicker(state.tickerPool);
    syncSortHeaders();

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

    let lowestCost = null;
    for (const item of live) {
      if (lowestCost === null || compareDecimal(item.effective_task_cost, lowestCost) < 0) {
        lowestCost = item.effective_task_cost;
      }
    }
    el("kpi-lowest").textContent = lowestCost !== null ? formatYuan(lowestCost) : "-";

    el("live-count-badge").textContent = String(live.length);
    el("unranked-count-badge").textContent = String(unranked.length);
    el("ref-count-badge").textContent = String(reference.length);
    state.lastRefCount = reference.length;
    syncRefCollapse();

    const sortLabels = {
      cost: "任务总花费",
      unit_price: "单价",
      vram: "总显存",
      value: "每 GB 显存时价",
    };
    el("live-subtitle").textContent =
      `${data.runtime_minutes} 分钟 · ${sortLabels[state.sortKey] || "任务总花费"}${state.sortDir === "asc" ? "升序" : "降序"} · 点击行展开全部数据`;

    const hasFilters = Boolean(
      state.gpuModel || state.gpuCount || state.maxCost || state.section !== "all" || state.providerFilter
    );

    const liveBody = el("live-tbody");
    renderRowsBatched(
      liveBody,
      live,
      (offer, idx) => {
        const tr = document.createElement("tr");
        const key = offerKey(offer);
        if (state.compareMap.has(key)) tr.classList.add("is-selected");

        tr.appendChild(buildProviderCell(offer, true));
        tr.appendChild(buildSpecCell(offer));

        const totalTd = node("td", "col-total num");
        totalTd.setAttribute("data-label", "预计总价");
        totalTd.appendChild(node("div", "price-hero", formatYuan(offer.effective_task_cost)));
        if (offer.billed_minutes && offer.billed_minutes !== data.runtime_minutes) {
          totalTd.appendChild(node("div", "cell-sub", `计 ${offer.billed_minutes}m`));
        }
        const isLiveGoodDeal = Boolean(
          offer.ranked === true &&
            offer.evidence_live !== false &&
            offer.deal &&
            offer.deal.is_good_deal === true &&
            offer.deal.badge_eligible !== false
        );
        if (isLiveGoodDeal) {
          const dealEl = buildDealInline(offer, true);
          if (dealEl) totalTd.appendChild(dealEl);
        }
        tr.appendChild(totalTd);

        tr.appendChild(buildLinkCell(offer, "直达核验"));
        return attachRowToggle(tr, offer, 4, { rankIndex: idx + 1, allowCompare: true });
      },
      "当前筛选条件下暂无符合 S2+/P2+ 准入标准的实时有货条目",
      4,
      renderGen,
      hasFilters ? resetFilters : null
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

          tr.appendChild(buildEvidenceCell(offer, true));
          tr.appendChild(buildLinkCell(offer, "直达核验"));
          return attachRowToggle(tr, offer, 6);
        },
        "",
        6,
        renderGen
      );
    } else {
      nextTableRenderSeq(unrankedBody);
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
        tr.appendChild(buildEvidenceCell(offer, true));

        const reasonTd = document.createElement("td");
        const tags = node("div", "tag-row");
        (offer.reasons || []).forEach((r) => {
          tags.appendChild(node("span", "tag tag-bad", REASON_LABELS[r] || r));
        });
        reasonTd.appendChild(tags);
        tr.appendChild(reasonTd);

        tr.appendChild(buildLinkCell(offer, "直达平台"));
        return attachRowToggle(tr, offer, 6);
      },
      "参考区当前为空",
      6,
      renderGen
    );
  }

  /* -------- Wishlist Intents & SSE Log -------- */

  function renderIntents(intents) {
    const list = el("intent-list");
    if (!list) return;
    list.replaceChildren();
    const items = Array.isArray(intents) ? intents : [];
    const enabledCount = items.filter((i) => i.enabled).length;
    el("kpi-intents").textContent = `${enabledCount} / ${items.length}`;

    if (!items.length) {
      list.appendChild(node("div", "empty-inline", "暂无愿望单，添加后将自动加速轮询并推送提醒"));
      return;
    }

    items.forEach((item) => {
      const card = node("div", `intent-card ${item.enabled ? "" : "disabled"}`);

      const head = node("div", "intent-head");
      head.appendChild(node("span", "intent-title num", `${item.gpu_model_norm} × ${item.gpu_count}`));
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
    if (!log) return;
    const placeholder = typeof log.querySelector === "function" ? log.querySelector(".event-item.muted") : null;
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

  /* -------- Command Palette Search (/ or Cmd+K) -------- */

  function buildCmdResults(query) {
    const q = (query || "").trim().toLowerCase();
    const out = [];

    Array.from(state.knownModels)
      .sort((a, b) => a.localeCompare(b))
      .forEach((model) => {
        if (!q || model.toLowerCase().includes(q)) {
          const isSelected = Boolean(
            state.gpuModel && state.gpuModel.toLowerCase() === model.toLowerCase()
          );
          out.push({
            kind: "卡型筛选",
            title: model,
            sub: isSelected ? "当前已选 · 再次点击取消筛选" : "应用精确卡型筛选",
            selected: isSelected,
            run: () => {
              el("gpu-filter").value = isSelected ? "" : model;
              applyFilters();
            },
          });
        }
      });

    Array.from(state.knownProviders).forEach((prov) => {
      const label = providerLabel(prov);
      if (!q || prov.toLowerCase().includes(q) || label.toLowerCase().includes(q)) {
        const isSelected = Boolean(state.providerFilter && state.providerFilter === prov);
        out.push({
          kind: "平台定位",
          title: label,
          sub: isSelected ? "当前已选 · 再次点击取消筛选" : `仅显示 ${label} (${prov})`,
          selected: isSelected,
          run: () => {
            state.providerFilter = isSelected ? "" : prov;
            if (state.lastOffersData) renderOffers(state.lastOffersData);
          },
        });
      }
    });

    const livePool = state.lastOffersData && Array.isArray(state.lastOffersData.live) ? state.lastOffersData.live : [];
    let offerAdded = 0;
    for (const offer of livePool) {
      const title = offerDisplayTitle(offer);
      if (
        !q ||
        title.toLowerCase().includes(q) ||
        (offer.provider || "").toLowerCase().includes(q)
      ) {
        out.push({
          kind: "查看趋势",
          title,
          sub: `${unitPrice(offer)} · 总价 ${formatYuan(offer.effective_task_cost)}`,
          selected: false,
          run: () => openTrend(offer),
        });
        offerAdded += 1;
      }
      if (offerAdded >= 12) break;
    }

    return out;
  }

  function syncCmdActiveItem() {
    const list = el("cmd-results");
    if (!list || !list.children) return;
    Array.from(list.children).forEach((child, idx) => {
      if (child.classList && typeof child.classList.toggle === "function") {
        child.classList.toggle("active", idx === state.cmdIndex);
      }
      if (idx === state.cmdIndex && typeof child.scrollIntoView === "function") {
        child.scrollIntoView({ block: "nearest" });
      }
    });
  }

  function renderCmdResults() {
    const list = el("cmd-results");
    if (!list) return;
    list.replaceChildren();
    if (!state.cmdItems.length) {
      list.appendChild(node("div", "empty-inline", "未匹配到对应卡型或平台"));
      return;
    }
    if (state.cmdIndex >= state.cmdItems.length) state.cmdIndex = -1;
    let selectedBtn = null;
    state.cmdItems.forEach((item, idx) => {
      const classes = ["cmd-item"];
      if (item.selected) classes.push("selected");
      if (idx === state.cmdIndex) classes.push("active");
      const btn = node("button", classes.join(" "));
      btn.type = "button";
      const left = node("span", "", `${item.title}`);
      const right = node("span", "cmd-item-sub num", `${item.kind} · ${item.sub}`);
      btn.appendChild(left);
      btn.appendChild(right);
      btn.addEventListener("mouseenter", () => {
        if (state.cmdIndex !== -1) {
          state.cmdIndex = -1;
          syncCmdActiveItem();
        }
      });
      btn.addEventListener("click", () => {
        closeCmdPalette();
        item.run();
      });
      if (item.selected && !selectedBtn) selectedBtn = btn;
      list.appendChild(btn);
    });
    if (selectedBtn && typeof selectedBtn.scrollIntoView === "function") {
      selectedBtn.scrollIntoView({ block: "nearest" });
    }
  }

  function openCmdPalette() {
    const modal = el("cmd-modal");
    const input = el("cmd-input");
    if (!modal || !input) return;
    state.cmdOpen = true;
    state.cmdIndex = -1;
    input.value = "";
    state.cmdItems = buildCmdResults("");
    renderCmdResults();
    modal.classList.remove("hidden");
    if (typeof input.focus === "function") input.focus();
  }

  function closeCmdPalette() {
    const modal = el("cmd-modal");
    state.cmdOpen = false;
    if (modal) modal.classList.add("hidden");
  }

  /* -------- Data Loading -------- */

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
      renderOffers({ runtime_minutes: state.runtimeMinutes });
      el("last-updated").textContent = "报价同步失败";
      throw err;
    }
    if (generation !== state.generation.offers) return;
    renderOffers(data);
    el("last-updated").textContent = `同步 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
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

  /* -------- Native SVG Trend Modal (Theme-Aware + All R2 Defenses) -------- */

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

  function intervalStatusMeta(item, theme) {
    const t = theme || getSvgTheme();
    if (item.availability === "unavailable") {
      return { label: "确认缺货", tagCls: "tag-bad", color: t.redSolid };
    }
    if (item.availability === "available" && item.price !== null && item.price !== undefined) {
      return { label: "有货实价", tagCls: "tag-ok", color: t.greenSolid };
    }
    if (item.availability === "available") {
      return { label: "有货无实价", tagCls: "tag-warn", color: t.yellowSolid };
    }
    return { label: "未知", tagCls: "", color: t.axisLine };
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

    const reasons = Array.isArray(deal.reasons) ? deal.reasons : [];
    const queryCovDisplay = formatCoverageDisplay(
      deal.query_coverage,
      deal.query_coverage_ok,
      reasons.includes("low_query_coverage")
    );
    const priceCovDisplay =
      deal.price_coverage !== null && deal.price_coverage !== undefined
        ? formatCoverageDisplay(
            deal.price_coverage,
            deal.price_coverage_ok,
            reasons.includes("low_price_coverage")
          )
        : "无有货样本";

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
        val: `查 ${queryCovDisplay}`,
        sub: `价 ${priceCovDisplay}`,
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
    const theme = getSvgTheme();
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
    const plotRight = padL + plotW;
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
    const bindHover = (target, tip) => {
      target.appendChild(svgNode(ns, "title", null, tip));
      target.addEventListener("mouseenter", () => {
        hoverEl.textContent = tip;
      });
      target.addEventListener("mouseleave", () => {
        hoverEl.textContent = "悬停曲线查看时段详情";
      });
    };

    // Offline SVG diagonal hatch pattern for truncated prefix (P2-02)
    const defs = svgNode(ns, "defs");
    const hatch = svgNode(ns, "pattern", {
      id: "trend-trunc-hatch",
      patternUnits: "userSpaceOnUse",
      width: 8,
      height: 8,
    });
    hatch.appendChild(
      svgNode(ns, "rect", { x: 0, y: 0, width: 8, height: 8, fill: theme.truncBg })
    );
    hatch.appendChild(
      svgNode(ns, "path", {
        d: "M0,8 L8,0 M-2,2 L2,-2 M6,10 L10,6",
        stroke: theme.truncStroke,
        "stroke-width": 1.2,
      })
    );
    defs.appendChild(hatch);
    svg.appendChild(defs);

    // Background frame
    svg.appendChild(
      svgNode(ns, "rect", {
        x: padL,
        y: padT,
        width: plotW,
        height: plotH,
        fill: theme.bg,
        stroke: theme.grid,
        "stroke-width": 1,
      })
    );

    // Normalize intervals into clipped [s, e] entries strictly within [t0, t1]
    const normIntervals = [];
    intervals.forEach((item) => {
      const rawS = Date.parse(item.start);
      const rawE = Date.parse(item.end);
      if (!Number.isFinite(rawS) || !Number.isFinite(rawE) || rawE <= rawS) return;
      const s = Math.max(t0, Math.min(t1, rawS));
      const e = Math.max(t0, Math.min(t1, rawE));
      if (e <= s) return;
      const isPriced =
        item.availability === "available" && item.price !== null && item.price !== undefined;
      const numPrice = isPriced ? Number(item.price) : null;
      normIntervals.push({
        item,
        s,
        e,
        isPriced: Boolean(isPriced && numPrice !== null && Number.isFinite(numPrice)),
        numPrice: numPrice !== null && Number.isFinite(numPrice) ? numPrice : null,
      });
    });

    // Separate truncated prefix ("较早区间未展示") from unobserved gaps (P2-02)
    const gaps = [];
    let cursor = t0;
    let truncPrefix = null;
    if (data.truncated && normIntervals.length) {
      const firstStart = normIntervals[0].s;
      if (firstStart > t0) {
        const tx = xOf(firstStart);
        const tw = Math.max(0, tx - padL);
        const tip = `较早区间未展示：${formatDateTime(data.window_start, true)} ~ ${formatDateTime(normIntervals[0].item.start, true)}（已按上限展示最近 ${intervals.length} 段，非缺测；均价 / P20 / 覆盖率仍按完整窗口计算）`;
        truncPrefix = { x: padL, width: tw, endX: tx, tip };
        if (tw > 0) {
          const truncRect = svgNode(ns, "rect", {
            x: padL.toFixed(3),
            y: padT,
            width: tw.toFixed(3),
            height: plotH,
            fill: "url(#trend-trunc-hatch)",
            "data-kind": "truncated-prefix",
          });
          bindHover(truncRect, tip);
          svg.appendChild(truncRect);
          svg.appendChild(
            svgNode(ns, "line", {
              x1: tx.toFixed(3),
              y1: padT,
              x2: tx.toFixed(3),
              y2: plotBottom,
              stroke: theme.truncStroke,
              "stroke-width": 1.2,
              "stroke-dasharray": "3 2",
              "data-kind": "truncated-divider",
            })
          );
        }
        cursor = firstStart;
      }
    }

    // Detect all true unobserved gaps (> 1s, including 2-second gaps) strictly after cursor
    normIntervals.forEach((seg) => {
      if (seg.s - cursor > 1000) {
        gaps.push([cursor, seg.s]);
      }
      if (seg.e > cursor) cursor = seg.e;
    });
    if (t1 - cursor > 1000) {
      gaps.push([cursor, t1]);
    }

    const denseMode = normIntervals.length > 240;
    const plotHitTargets = [];

    if (!denseMode) {
      gaps.forEach(([gs, ge]) => {
        const gx = xOf(gs);
        const geX = xOf(ge);
        const gw = Math.max(0, geX - gx);
        if (gw <= 0) return;
        const tip = `缺测/未知：${formatDateTime(new Date(gs).toISOString(), true)} ~ ${formatDateTime(new Date(ge).toISOString(), true)}（${formatDurationSeconds((ge - gs) / 1000)}，不填零）`;
        const gapRect = svgNode(ns, "rect", {
          x: gx.toFixed(3),
          y: padT,
          width: gw.toFixed(3),
          height: plotH,
          fill: theme.gap,
          "fill-opacity": 0.9,
          "data-kind": "gap-seg",
        });
        bindHover(gapRect, tip);
        svg.appendChild(gapRect);
      });
    }

    const priceValues = [];
    normIntervals.forEach((seg) => {
      if (seg.isPriced && seg.numPrice !== null) priceValues.push(seg.numPrice);
    });
    [deal.weighted_mean, deal.p20, deal.current_price].forEach((raw) => {
      if (raw !== null && raw !== undefined) {
        const n = Number(raw);
        if (Number.isFinite(n)) priceValues.push(n);
      }
    });

    // Build pixel-column buckets when dense (> 240 segments) to stay smooth while preserving gaps/status (P2-03)
    const numCols = Math.ceil(plotW);
    const buckets = denseMode ? new Array(numCols).fill(null) : null;
    if (denseMode && buckets) {
      const getBucket = (col) => {
        if (!buckets[col]) {
          const colX0 = padL + col;
          const colX1 = Math.min(plotRight, colX0 + 1);
          buckets[col] = {
            col,
            colX0,
            colX1,
            minX: colX1,
            maxX: colX0,
            count: 0,
            firstStart: Infinity,
            lastEnd: -Infinity,
            pricedCount: 0,
            pricedMin: Infinity,
            pricedMax: -Infinity,
            pricedMinX: colX1,
            pricedMaxX: colX0,
            firstPricedS: Infinity,
            lastPricedE: -Infinity,
            lastPricedVal: null,
            firstPricedVal: null,
            hasUnavailable: false,
            hasUnpriced: false,
            hasGap: false,
            gapMinX: colX1,
            gapMaxX: colX0,
          };
        }
        return buckets[col];
      };

      normIntervals.forEach((seg) => {
        const x1 = xOf(seg.s);
        const x2 = xOf(seg.e);
        const cStart = Math.max(0, Math.min(numCols - 1, Math.floor(x1 - padL)));
        const cEnd = Math.max(cStart, Math.min(numCols - 1, Math.floor(Math.max(x1, x2 - 1e-9) - padL)));
        for (let c = cStart; c <= cEnd; c++) {
          const b = getBucket(c);
          const cx1 = Math.max(b.colX0, x1);
          const cx2 = Math.min(b.colX1, x2);
          b.minX = Math.min(b.minX, cx1);
          b.maxX = Math.max(b.maxX, cx2);
          b.count += 1;
          if (seg.s < b.firstStart) b.firstStart = seg.s;
          if (seg.e > b.lastEnd) b.lastEnd = seg.e;
          if (seg.isPriced && seg.numPrice !== null) {
            b.pricedCount += 1;
            if (seg.numPrice < b.pricedMin) b.pricedMin = seg.numPrice;
            if (seg.numPrice > b.pricedMax) b.pricedMax = seg.numPrice;
            b.pricedMinX = Math.min(b.pricedMinX, cx1);
            b.pricedMaxX = Math.max(b.pricedMaxX, cx2);
            if (seg.s < b.firstPricedS) {
              b.firstPricedS = seg.s;
              b.firstPricedVal = seg.numPrice;
            }
            if (seg.e > b.lastPricedE) {
              b.lastPricedE = seg.e;
              b.lastPricedVal = seg.numPrice;
            }
          } else if (seg.item.availability === "unavailable") {
            b.hasUnavailable = true;
          } else if (seg.item.availability === "available") {
            b.hasUnpriced = true;
          }
        }
      });

      gaps.forEach(([gs, ge]) => {
        const gx1 = xOf(gs);
        const gx2 = xOf(ge);
        const cStart = Math.max(0, Math.min(numCols - 1, Math.floor(gx1 - padL)));
        const cEnd = Math.max(cStart, Math.min(numCols - 1, Math.floor(Math.max(gx1, gx2 - 1e-9) - padL)));
        for (let c = cStart; c <= cEnd; c++) {
          const b = getBucket(c);
          b.hasGap = true;
          b.gapMinX = Math.min(b.gapMinX, Math.max(b.colX0, gx1));
          b.gapMaxX = Math.max(b.gapMaxX, Math.min(b.colX1, gx2));
          if (gs < b.firstStart) b.firstStart = gs;
          if (ge > b.lastEnd) b.lastEnd = ge;
        }
      });

      buckets.forEach((b) => {
        if (!b || !b.hasGap) return;
        const gw = Math.max(0, b.gapMaxX - b.gapMinX);
        if (gw > 0) {
          svg.appendChild(
            svgNode(ns, "rect", {
              x: b.gapMinX.toFixed(3),
              y: padT,
              width: gw.toFixed(3),
              height: plotH,
              fill: theme.gap,
              "fill-opacity": 0.9,
              "data-kind": "gap-marker",
            })
          );
        }
        // Preserve visibility of sub-pixel gaps inside a dense column without exceeding column bounds
        if (gw < 0.8) {
          svg.appendChild(
            svgNode(ns, "rect", {
              x: b.colX0.toFixed(3),
              y: padT,
              width: (b.colX1 - b.colX0).toFixed(3),
              height: 5,
              fill: theme.axisLine,
              "fill-opacity": 0.75,
              "data-kind": "gap-tick",
            })
          );
        }
      });
    }

    if (!priceValues.length) {
      svg.appendChild(
        svgNode(
          ns,
          "text",
          {
            x: padL + plotW / 2,
            y: padT + plotH / 2,
            "text-anchor": "middle",
            fill: theme.axis,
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
            x2: plotRight,
            y2: y.toFixed(2),
            stroke: theme.grid,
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
              fill: theme.axis,
              "font-size": 11,
            },
            formatYAxisYuan(val)
          )
        );
      }

      if (!denseMode) {
        // Sparse mode: clip visible lines strictly to exact [xOf(s), xOf(e)] (zero overshoot, P2-03)
        let prevPricedEnd = null;
        let prevPricedY = null;
        normIntervals.forEach((seg) => {
          const { item, s, e, isPriced, numPrice } = seg;
          if (!isPriced || numPrice === null) {
            prevPricedEnd = null;
            prevPricedY = null;
            return;
          }
          const x1 = xOf(s);
          const x2 = xOf(e);
          const y = yOf(numPrice);
          const w = Math.max(0, x2 - x1);

          if (w > 0) {
            svg.appendChild(
              svgNode(ns, "rect", {
                x: x1.toFixed(3),
                y: y.toFixed(2),
                width: w.toFixed(3),
                height: Math.max(0, plotBottom - y).toFixed(2),
                fill: theme.line,
                "fill-opacity": 0.1,
                "data-kind": "price-area",
              })
            );
          }

          // Vertical connector ONLY when touching (<= 1s clock seam)
          if (prevPricedEnd !== null && prevPricedY !== null && Math.abs(s - prevPricedEnd) <= 1000) {
            svg.appendChild(
              svgNode(ns, "line", {
                x1: x1.toFixed(3),
                y1: prevPricedY.toFixed(2),
                x2: x1.toFixed(3),
                y2: y.toFixed(2),
                stroke: theme.line,
                "stroke-width": 2,
                "data-kind": "price-conn",
              })
            );
          }

          svg.appendChild(
            svgNode(ns, "line", {
              x1: x1.toFixed(3),
              y1: y.toFixed(2),
              x2: x2.toFixed(3),
              y2: y.toFixed(2),
              stroke: theme.line,
              "stroke-width": 2.4,
              "stroke-linecap": "butt",
              "data-kind": "price-seg",
            })
          );

          const tip = `${formatDateTime(item.start, true)} ~ ${formatDateTime(item.end, true)}（${formatDurationSeconds((e - s) / 1000)}）· 有货实价 ${formatYuan(item.price)} ${unit}`;
          const hitW = Math.min(plotW, Math.max(6, w));
          const hitX = Math.max(padL, Math.min(x1, plotRight - hitW));
          const hitRect = svgNode(ns, "rect", {
            x: hitX.toFixed(3),
            y: padT,
            width: Math.max(1, hitW).toFixed(3),
            height: plotH,
            fill: "transparent",
            "data-kind": "hit",
          });
          bindHover(hitRect, tip);
          plotHitTargets.push(hitRect);

          prevPricedEnd = e;
          prevPricedY = y;
        });
      } else if (buckets) {
        // Dense mode: per-pixel-column aggregation strictly bounded to real [pricedMinX, pricedMaxX]
        let prevBucket = null;
        buckets.forEach((b) => {
          if (!b) {
            prevBucket = null;
            return;
          }
          if (b.pricedCount > 0) {
            const x1 = b.pricedMinX;
            const x2 = Math.max(x1, b.pricedMaxX);
            const w = Math.max(0, x2 - x1);
            const yTop = yOf(b.pricedMax);
            const yBot = yOf(b.pricedMin);

            if (w > 0) {
              svg.appendChild(
                svgNode(ns, "rect", {
                  x: x1.toFixed(3),
                  y: yTop.toFixed(2),
                  width: w.toFixed(3),
                  height: Math.max(0, plotBottom - yTop).toFixed(2),
                  fill: theme.line,
                  "fill-opacity": 0.1,
                  "data-kind": "price-area",
                })
              );
            }

            if (
              prevBucket &&
              prevBucket.pricedCount > 0 &&
              !prevBucket.hasGap &&
              !prevBucket.hasUnavailable &&
              !prevBucket.hasUnpriced &&
              !b.hasGap &&
              !b.hasUnavailable &&
              !b.hasUnpriced &&
              Math.abs(b.firstPricedS - prevBucket.lastPricedE) <= 1000 &&
              prevBucket.lastPricedVal !== null &&
              b.firstPricedVal !== null
            ) {
              svg.appendChild(
                svgNode(ns, "line", {
                  x1: x1.toFixed(3),
                  y1: yOf(prevBucket.lastPricedVal).toFixed(2),
                  x2: x1.toFixed(3),
                  y2: yOf(b.firstPricedVal).toFixed(2),
                  stroke: theme.line,
                  "stroke-width": 1.6,
                  "data-kind": "price-conn",
                })
              );
            }

            if (b.pricedMax > b.pricedMin) {
              const cx = (x1 + x2) / 2;
              svg.appendChild(
                svgNode(ns, "line", {
                  x1: cx.toFixed(3),
                  y1: yTop.toFixed(2),
                  x2: cx.toFixed(3),
                  y2: yBot.toFixed(2),
                  stroke: theme.line,
                  "stroke-width": Math.max(1, Math.min(2, w || 1)).toFixed(2),
                  "data-kind": "price-agg",
                })
              );
            } else {
              svg.appendChild(
                svgNode(ns, "line", {
                  x1: x1.toFixed(3),
                  y1: yTop.toFixed(2),
                  x2: x2.toFixed(3),
                  y2: yTop.toFixed(2),
                  stroke: theme.line,
                  "stroke-width": 2.4,
                  "stroke-linecap": "butt",
                  "data-kind": "price-agg",
                })
              );
            }
          }

          const stateNotes = [];
          if (b.pricedCount > 0) {
            const pText =
              b.pricedMin === b.pricedMax
                ? `${formatYuan(b.pricedMin)} ${unit}`
                : `${formatYuan(b.pricedMin)} ~ ${formatYuan(b.pricedMax)} ${unit}`;
            stateNotes.push(`实价 ${pText}`);
          }
          if (b.hasUnpriced) stateNotes.push("含无实价");
          if (b.hasUnavailable) stateNotes.push("含确认缺货");
          if (b.hasGap) stateNotes.push("含缺测留白");
          const tip = `${formatDateTime(new Date(b.firstStart).toISOString(), true)} ~ ${formatDateTime(new Date(b.lastEnd).toISOString(), true)}（聚合 ${b.count} 段）· ${stateNotes.join(" / ")}`;
          const hitRect = svgNode(ns, "rect", {
            x: b.colX0.toFixed(3),
            y: padT,
            width: Math.max(1, b.colX1 - b.colX0).toFixed(3),
            height: plotH,
            fill: "transparent",
            "data-kind": "hit",
          });
          bindHover(hitRect, tip);
          plotHitTargets.push(hitRect);
          prevBucket = b;
        });
      }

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
            x2: plotRight,
            y2: meanY.toFixed(2),
            stroke: theme.mean,
            "stroke-width": 1.3,
            "stroke-dasharray": "5 4",
          })
        );
        const labelY = closeLabels ? meanY - 5 : Math.max(padT + 11, meanY - 4);
        svg.appendChild(
          svgNode(
            ns,
            "text",
            {
              x: plotRight - 4,
              y: labelY.toFixed(2),
              "text-anchor": "end",
              fill: theme.mean,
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
            x2: plotRight,
            y2: p20Y.toFixed(2),
            stroke: theme.p20,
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
              x: plotRight - 4,
              y: labelY.toFixed(2),
              "text-anchor": "end",
              fill: theme.p20,
              "font-size": 10.5,
              "font-weight": 600,
            },
            `P20 ${formatYuan(deal.p20)}`
          )
        );
      }

      // Append separate hover overlay after visible strokes
      plotHitTargets.forEach((h) => svg.appendChild(h));

      // Current price marker at window right edge
      if (deal.current_price !== null && deal.current_price !== undefined) {
        const curVal = Number(deal.current_price);
        if (Number.isFinite(curVal)) {
          const cy = yOf(curVal);
          const dot = svgNode(ns, "circle", {
            cx: plotRight.toFixed(2),
            cy: cy.toFixed(2),
            r: 4.5,
            fill: deal.is_good_deal ? theme.p20 : theme.line,
            stroke: theme.dotStroke,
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
        fill: theme.trackBg,
        stroke: theme.trackBorder,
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
          fill: theme.axis,
          "font-size": 10,
        },
        "状态带"
      )
    );

    if (truncPrefix && truncPrefix.width > 0) {
      const truncTrack = svgNode(ns, "rect", {
        x: truncPrefix.x.toFixed(3),
        y: trackY,
        width: truncPrefix.width.toFixed(3),
        height: trackH,
        fill: "url(#trend-trunc-hatch)",
        "data-kind": "truncated-track",
      });
      bindHover(truncTrack, truncPrefix.tip);
      svg.appendChild(truncTrack);
    }

    if (!denseMode) {
      const statusHits = [];
      normIntervals.forEach((seg) => {
        const { item, s, e } = seg;
        const meta = intervalStatusMeta(item, theme);
        const sx = xOf(s);
        const ex = xOf(e);
        const sw = Math.max(0, ex - sx);
        const bar = svgNode(ns, "rect", {
          x: sx.toFixed(3),
          y: trackY,
          width: sw.toFixed(3),
          height: trackH,
          fill: meta.color,
          "data-kind": "status-seg",
        });
        const priceText =
          item.price !== null && item.price !== undefined
            ? ` · ${formatYuan(item.price)} ${unit}`
            : "";
        const tip = `${formatDateTime(item.start, true)} ~ ${formatDateTime(item.end, true)}（${formatDurationSeconds((e - s) / 1000)}）· ${meta.label}${priceText}`;
        svg.appendChild(bar);

        const hitW = Math.min(plotW, Math.max(6, sw));
        const hitX = Math.max(padL, Math.min(sx, plotRight - hitW));
        const sHit = svgNode(ns, "rect", {
          x: hitX.toFixed(3),
          y: trackY,
          width: Math.max(1, hitW).toFixed(3),
          height: trackH,
          fill: "transparent",
          "data-kind": "status-hit",
        });
        bindHover(sHit, tip);
        statusHits.push(sHit);
      });
      statusHits.forEach((h) => svg.appendChild(h));
    } else if (buckets) {
      buckets.forEach((b) => {
        if (!b) return;
        const bands = [];
        if (b.pricedCount > 0) bands.push(theme.greenSolid);
        if (b.hasUnpriced) bands.push(theme.yellowSolid);
        if (b.hasUnavailable) bands.push(theme.redSolid);
        if (b.hasGap) bands.push(theme.trackBg);
        if (!bands.length) return;
        const sx = b.hasGap ? Math.min(b.minX, b.gapMinX) : b.minX;
        const ex = b.hasGap ? Math.max(b.maxX, b.gapMaxX) : b.maxX;
        const sw = Math.max(0, Math.min(b.colX1, ex) - Math.max(b.colX0, sx));
        if (sw <= 0) return;
        const bandH = trackH / bands.length;
        bands.forEach((color, idx) => {
          svg.appendChild(
            svgNode(ns, "rect", {
              x: Math.max(b.colX0, sx).toFixed(3),
              y: (trackY + idx * bandH).toFixed(2),
              width: sw.toFixed(3),
              height: bandH.toFixed(2),
              fill: color,
              "data-kind": "status-agg",
            })
          );
        });
      });
    }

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
          stroke: theme.axisLine,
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
            fill: theme.axis,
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

    const intervals = Array.isArray(data.intervals) ? data.intervals : [];
    const noteEl = el("trend-note");
    if (data.truncated) {
      noteEl.textContent = `已展示最近 ${intervals.length} 段轨迹，较早区间未展示（已在画布左侧斜纹标注，非缺测）；上方均价 / P20 / 覆盖率仍基于完整窗口计算。`;
      noteEl.classList.remove("hidden");
    } else {
      noteEl.classList.add("hidden");
    }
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
      // Persist degraded snapshot so subsequent theme switches cannot resurrect stale live price.
      state.trend.renderedData = degraded;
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
    const segLabel = data.truncated
      ? `已展示最近 ${data.intervals.length} 段（较早区间未展示）`
      : `共 ${data.intervals.length} 段归一化区间`;
    el("trend-subtitle").textContent = `配置 ${data.config_hash} · 历史口径 ${unit} · ${segLabel}`;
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

  /* -------- T2 Browser Relay Drawer -------- */

  function updateRelayNavBadge(data) {
    const badge = el("relay-nav-badge");
    if (!badge) return;
    const providers = data && Array.isArray(data.providers) ? data.providers : [];
    const alertCount = providers.filter(
      (p) =>
        p.status === "circuit_open" ||
        p.status === "revoke_pending" ||
        p.cleanup_pending === true ||
        (p.configured && p.health_status === "red")
    ).length;
    const configuredCount = providers.filter((p) => p.configured).length;
    if (alertCount > 0) {
      badge.textContent = `!${alertCount}`;
      badge.className = "relay-nav-badge is-alert num";
      return;
    }
    if (configuredCount > 0) {
      badge.textContent = String(configuredCount);
      badge.className = "relay-nav-badge num";
      return;
    }
    badge.textContent = "0";
    badge.className = "relay-nav-badge hidden num";
  }

  function renderRelayDrawer(data) {
    const list = el("relay-provider-list");
    const warn = el("relay-keyring-warn");
    if (!list) return;
    if (warn) {
      const keyringOff = Boolean(data && data.keyring_available === false);
      warn.classList.toggle("hidden", !keyringOff);
    }
    list.replaceChildren();
    const providers = data && Array.isArray(data.providers) ? data.providers : [];
    const countEl = el("relay-provider-count");
    if (countEl) countEl.textContent = String(providers.length);
    if (!providers.length) {
      list.appendChild(node("div", "empty-inline", "暂无已登记的 T2 平台"));
      return;
    }
    providers.forEach((item) => {
      const isRevokePending = item.status === "revoke_pending" || item.cleanup_pending === true;
      const isOpen = item.status === "circuit_open";
      const isHealthRed = Boolean(item.configured && item.health_status === "red");
      const isAlert = isOpen || isRevokePending || isHealthRed;
      const alias = item.account_alias || "relay-default";
      const card = node("div", `relay-provider-card${isAlert ? " is-circuit-open" : ""}`);
      const head = node("div", "relay-card-head");
      const titleText = item.display_name || providerLabel(item.provider);
      head.appendChild(
        node(
          "span",
          "relay-card-title",
          alias !== "relay-default" ? `${titleText} (${alias})` : titleText
        )
      );
      let meta = RELAY_STATUS_META[item.status] || RELAY_STATUS_META.unconfigured;
      if (isRevokePending) {
        meta = RELAY_STATUS_META.revoke_pending;
      } else if (!isOpen && isHealthRed) {
        meta = { label: "监控异常 · 已暂停", cls: "pill-bad" };
      } else if (item.status === "synced_standby" && item.adapter_mounted !== false && item.configured) {
        meta = { label: "已同步 · 冷却待探", cls: "pill-warn" };
      }
      head.appendChild(node("span", `pill ${meta.cls}`, meta.label));
      card.appendChild(head);

      const metaRow = node("div", "relay-card-meta num");
      metaRow.appendChild(node("span", "", `最小间隔 ≥ ${item.min_interval_seconds || 60}s`));
      metaRow.appendChild(node("span", "", `别名 ${alias}`));
      if (item.configured) {
        metaRow.appendChild(node("span", "", `Cookie ${item.cookie_count || 0}`));
        const hNames = Array.isArray(item.header_names) ? item.header_names : [];
        if (hNames.length) metaRow.appendChild(node("span", "", `头 ${hNames.join(",")}`));
        if (item.synced_at) {
          metaRow.appendChild(node("span", "", `同步 ${formatDateTime(item.synced_at, true)}`));
        }
        if (item.retry_at) {
          metaRow.appendChild(node("span", "", `下次可探 ${formatDateTime(item.retry_at, true)}`));
        }
      } else if (!isRevokePending) {
        metaRow.appendChild(node("span", "", "未配置会话"));
      }
      card.appendChild(metaRow);

      if (isRevokePending) {
        card.appendChild(
          node(
            "p",
            "relay-circuit-callout",
            "已停止轮询并失效旧报价，但本机系统钥匙串中的旧凭据尚未清除。请确认钥匙串已解锁后点击下方「重试清除凭据」。"
          )
        );
      } else if (isOpen || isHealthRed) {
        const reasonCode = item.last_error_reason || "";
        const reasonText =
          RELAY_ERROR_LABELS[reasonCode] || reasonCode || "会话失效或风控";
        const guidance =
          reasonCode === "schema"
            ? "上游返回结构发生变更，请检查适配器版本或稍后核验。"
            : reasonCode === "rate_limit"
              ? "已触发平台限流冷却，请等待冷却结束后再在 Chrome 扩展重新同步。"
              : "请在 Chrome 重新登录该平台并点击扩展「同步到 GPU Radar」一键恢复。";
        card.appendChild(
          node(
            "p",
            "relay-circuit-callout",
            `${isOpen ? "熔断原因" : "异常原因"}：${reasonText}。${guidance}`
          )
        );
      } else if (item.configured && item.adapter_mounted === false) {
        card.appendChild(
          node(
            "p",
            "relay-circuit-callout",
            `当前账号别名「${alias}」未挂载到实机轮询（默认仅监控 relay-default），不会自动抓取。`
          )
        );
      }

      const actions = node("div", "relay-card-actions");
      const safeConsole = safeHttpsUrl(item.console_url);
      if (safeConsole) {
        const link = node("a", "link-btn", "打开控制台");
        link.href = safeConsole;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        actions.appendChild(link);
      } else {
        actions.appendChild(node("span", "", ""));
      }

      if (item.configured || isRevokePending) {
        const revokeBtn = node(
          "button",
          isRevokePending ? "btn btn-probe" : "btn btn-ghost btn-xs",
          isRevokePending ? "重试清除凭据" : "撤销凭据"
        );
        revokeBtn.type = "button";
        revokeBtn.addEventListener("click", () => {
          revokeRelayProvider(item.provider, alias, revokeBtn);
        });
        actions.appendChild(revokeBtn);
      }
      card.appendChild(actions);
      list.appendChild(card);
    });
  }

  async function loadRelayStatus() {
    const generation = ++state.generation.relay;
    try {
      const data = await apiJson("/api/v1/auth/status");
      if (generation !== state.generation.relay) return;
      state.relay.data = data;
      updateRelayNavBadge(data);
      if (state.relay.open) renderRelayDrawer(data);
    } catch (err) {
      if (generation !== state.generation.relay) return;
      if (state.relay.open) {
        const list = el("relay-provider-list");
        if (list) {
          list.replaceChildren(
            node("div", "empty-inline", `读取 T2 接力状态失败：${err && err.message ? err.message : "连接异常"}`)
          );
        }
        showToast(`读取 T2 接力状态失败：${err && err.message ? err.message : "连接异常"}`, "err");
      }
    }
  }

  async function fetchRelayToken(rotate = false) {
    const tokenGen = ++state.relay.tokenGen;
    const fetchBtn = el("relay-token-fetch-btn");
    const rotateBtn = el("relay-token-rotate-btn");
    const copyBtn = el("relay-token-copy-btn");
    const codeEl = el("relay-token-value");
    if (fetchBtn) fetchBtn.disabled = true;
    if (rotateBtn) rotateBtn.disabled = true;
    try {
      const res = await apiJson("/api/v1/auth/pairing-token", {
        method: "POST",
        body: JSON.stringify({ rotate: Boolean(rotate) }),
      });
      if (!state.relay.open || tokenGen !== state.relay.tokenGen) return;
      state.relay.token = res && typeof res.token === "string" ? res.token : "";
      if (codeEl) {
        codeEl.textContent = state.relay.token || "••••••••••••••••••••••••••••••••";
      }
      if (copyBtn) copyBtn.disabled = !state.relay.token;
      showToast(rotate ? "配对口令已轮换，请在 Chrome 扩展中更新保存" : "已获取本机配对口令");
    } catch (err) {
      if (!state.relay.open || tokenGen !== state.relay.tokenGen) return;
      showToast(`获取配对口令失败：${err.message}`, "err");
    } finally {
      if (fetchBtn) fetchBtn.disabled = false;
      if (rotateBtn) rotateBtn.disabled = false;
    }
  }

  async function copyRelayToken() {
    if (!state.relay.token) return;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(state.relay.token);
        showToast("配对口令已复制到剪贴板");
      } else {
        showToast("当前环境不支持一键复制，请手动选中上方口令复制");
      }
    } catch {
      showToast("复制失败，请手动选中上方口令复制", "err");
    }
  }

  async function revokeRelayProvider(provider, accountAlias, btn) {
    if (btn) btn.disabled = true;
    try {
      const qs = new URLSearchParams({ account_alias: accountAlias });
      await apiJson(`/api/v1/auth/sync/${encodeURIComponent(provider)}?${qs.toString()}`, {
        method: "DELETE",
      });
      showToast(`已撤销 ${providerLabel(provider)} 接力凭据并退回参考区`);
      await Promise.all([loadRelayStatus(), loadHealth(), loadOffers()]);
    } catch (err) {
      showToast(`撤销失败：${err.message}`, "err");
      await loadRelayStatus();
      if (btn && btn.isConnected) btn.disabled = false;
    }
  }

  function openRelayDrawer() {
    state.relay.open = true;
    state.relay.tokenGen++;
    state.relay.token = "";
    const codeEl = el("relay-token-value");
    if (codeEl) codeEl.textContent = "••••••••••••••••••••••••••••••••";
    const copyBtn = el("relay-token-copy-btn");
    if (copyBtn) copyBtn.disabled = true;
    if (state.relay.data) renderRelayDrawer(state.relay.data);
    const modal = el("relay-modal");
    if (modal) modal.classList.remove("hidden");
    loadRelayStatus();
  }

  function closeRelayDrawer() {
    state.relay.open = false;
    state.relay.tokenGen++;
    state.relay.token = "";
    const codeEl = el("relay-token-value");
    if (codeEl) codeEl.textContent = "••••••••••••••••••••••••••••••••";
    const copyBtn = el("relay-token-copy-btn");
    if (copyBtn) copyBtn.disabled = true;
    const modal = el("relay-modal");
    if (modal) modal.classList.add("hidden");
  }

  /* -------- Lifecycle, Refresh & SSE -------- */

  async function loadAll() {
    const tasks = [loadHealth(), loadOffers(), loadIntents()];
    if (el("relay-open-btn")) tasks.push(loadRelayStatus());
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
    const lbl = el("refresh-btn-label");
    btn.disabled = true;
    if (lbl) lbl.textContent = "刷新中...";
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
      if (lbl) lbl.textContent = "立即刷新";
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
      renderOffers({ runtime_minutes: state.runtimeMinutes });
      invalidateTrendLiveState("实时流断开重连中");
      scheduleReload();
    };

    source.addEventListener("heartbeat", () => {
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

  /* -------- Filter Controls & Slider Sync -------- */

  function syncDurationSlider(minutes) {
    const slider = el("runtime-slider");
    const readout = el("runtime-slider-readout");
    if (slider) {
      slider.value = String(Math.min(1440, Math.max(30, minutes)));
    }
    if (readout) {
      readout.textContent = formatMinutesShort(minutes);
    }
  }

  function syncStickySidebarOffset() {
    if (
      typeof document.querySelector !== "function" ||
      !document.documentElement ||
      !document.documentElement.style ||
      typeof document.documentElement.style.setProperty !== "function"
    ) {
      return;
    }
    const consoleEl = document.querySelector(".sticky-console");
    if (!consoleEl || typeof consoleEl.offsetHeight !== "number" || consoleEl.offsetHeight <= 0) {
      return;
    }
    document.documentElement.style.setProperty("--side-sticky-top", `${consoleEl.offsetHeight + 12}px`);
  }

  function applyFilters(options = {}) {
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
    syncDurationSlider(minutes);
    syncRefCollapse();

    if (!options.keepExisting) {
      renderActiveFilterTags();
      syncStickySidebarOffset();
    }
    loadOffers().catch((err) => showToast(`筛选失败：${err.message}`, "err"));
  }

  function resetFilters() {
    el("runtime-input").value = "120";
    el("gpu-filter").value = "";
    el("count-filter").value = "";
    el("max-cost-filter").value = "";
    el("section-filter").value = "all";
    state.providerFilter = "";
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

    const themeBtn = el("theme-toggle-btn");
    if (themeBtn) {
      themeBtn.addEventListener("click", toggleThemeSmooth);
    }

    const cmdBtn = el("cmd-trigger-btn");
    if (cmdBtn) cmdBtn.addEventListener("click", openCmdPalette);
    const cmdCloseBtn = el("cmd-close-btn");
    if (cmdCloseBtn) cmdCloseBtn.addEventListener("click", closeCmdPalette);

    const cmdModal = el("cmd-modal");
    const cmdInput = el("cmd-input");
    if (cmdModal && cmdInput) {
      cmdModal.addEventListener("click", (ev) => {
        if (ev.target === cmdModal) closeCmdPalette();
      });
      cmdInput.addEventListener("input", () => {
        state.cmdIndex = -1;
        state.cmdItems = buildCmdResults(cmdInput.value);
        renderCmdResults();
      });
      cmdInput.addEventListener("keydown", (ev) => {
        if (ev.key === "ArrowDown") {
          ev.preventDefault();
          if (state.cmdItems.length) {
            state.cmdIndex = state.cmdIndex < 0 ? 0 : (state.cmdIndex + 1) % state.cmdItems.length;
            syncCmdActiveItem();
          }
        } else if (ev.key === "ArrowUp") {
          ev.preventDefault();
          if (state.cmdItems.length) {
            state.cmdIndex =
              state.cmdIndex <= 0 ? state.cmdItems.length - 1 : state.cmdIndex - 1;
            syncCmdActiveItem();
          }
        } else if (ev.key === "Enter") {
          ev.preventDefault();
          const chosen =
            state.cmdIndex >= 0
              ? state.cmdItems[state.cmdIndex]
              : cmdInput.value.trim()
                ? state.cmdItems[0]
                : null;
          if (chosen) {
            closeCmdPalette();
            chosen.run();
          }
        }
      });
    }

    const slider = el("runtime-slider");
    if (slider) {
      slider.addEventListener("input", () => {
        const val = positiveInt(slider.value, 525600);
        if (!val) return;
        el("runtime-input").value = String(val);
        syncDurationSlider(val);
        document.querySelectorAll(".chip[data-minutes]").forEach((chip) => {
          chip.classList.toggle("active", Number(chip.dataset.minutes) === val);
        });
        window.clearTimeout(state.sliderTimer);
        state.sliderTimer = window.setTimeout(() => {
          state.sliderTimer = null;
          applyFilters({ keepExisting: true });
        }, 220);
      });
      slider.addEventListener("change", () => {
        window.clearTimeout(state.sliderTimer);
        state.sliderTimer = null;
        const val = positiveInt(slider.value, 525600);
        if (!val) return;
        el("runtime-input").value = String(val);
        applyFilters({ keepExisting: true });
      });
    }

    document.querySelectorAll(".chip[data-minutes]").forEach((chip) => {
      chip.addEventListener("click", () => {
        el("runtime-input").value = chip.dataset.minutes || "120";
        applyFilters();
      });
    });

    document.querySelectorAll(".sort-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.sortKey;
        if (!key) return;
        if (state.sortKey === key) {
          state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
        } else {
          state.sortKey = key;
          state.sortDir = key === "vram" ? "desc" : "asc";
        }
        syncSortHeaders();
        if (state.lastOffersData) renderOffers(state.lastOffersData);
      });
    });

    const compareClearBtn = el("compare-clear-btn");
    if (compareClearBtn) {
      compareClearBtn.addEventListener("click", () => {
        state.compareOrder = [];
        state.compareMap.clear();
        closeCompareDrawer();
        renderCompareDock();
        if (state.lastOffersData) renderOffers(state.lastOffersData);
      });
    }
    const compareOpenBtn = el("compare-open-btn");
    if (compareOpenBtn) compareOpenBtn.addEventListener("click", openCompareDrawer);
    const compareCloseBtn = el("compare-close-btn");
    if (compareCloseBtn) compareCloseBtn.addEventListener("click", closeCompareDrawer);
    const compareDrawer = el("compare-drawer");
    if (compareDrawer) {
      compareDrawer.addEventListener("click", (ev) => {
        if (ev.target === compareDrawer) closeCompareDrawer();
      });
    }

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

    ["runtime-input", "count-filter", "max-cost-filter"].forEach((id) => {
      el(id).addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          applyFilters();
        }
      });
    });

    createGpuCombobox({
      boxId: "gpu-combobox",
      inputId: "gpu-filter",
      toggleId: "gpu-dropdown-toggle",
      menuId: "gpu-dropdown",
      includeAll: true,
      toggleUnselect: true,
      getSelected: () => state.gpuModel,
      onSelect: () => applyFilters(),
      onEnter: () => applyFilters(),
    });
    createGpuCombobox({
      boxId: "intent-gpu-combobox",
      inputId: "intent-gpu",
      toggleId: "intent-gpu-toggle",
      menuId: "intent-gpu-dropdown",
      includeAll: false,
      toggleUnselect: false,
    });
    document.addEventListener("click", (ev) => {
      const target = ev && ev.target;
      state.gpuComboboxes.forEach((cb) => {
        if (cb.isOpen() && !cb.containsTarget(target)) cb.close();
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

    const healthToggleBtn = el("health-toggle-btn");
    if (healthToggleBtn) {
      healthToggleBtn.addEventListener("click", () => {
        state.healthExpanded = !state.healthExpanded;
        try {
          if (typeof localStorage !== "undefined") {
            localStorage.setItem("gpu_radar_health_expanded", state.healthExpanded ? "1" : "0");
          }
        } catch {
          // Ignore storage quota errors
        }
        syncHealthCollapse();
        syncStickySidebarOffset();
      });
    }

    const relayOpenBtn = el("relay-open-btn");
    if (relayOpenBtn) relayOpenBtn.addEventListener("click", openRelayDrawer);
    const relayCloseBtn = el("relay-close-btn");
    if (relayCloseBtn) relayCloseBtn.addEventListener("click", closeRelayDrawer);
    const relayModal = el("relay-modal");
    if (relayModal) {
      relayModal.addEventListener("click", (ev) => {
        if (ev.target === relayModal) closeRelayDrawer();
      });
    }
    const relayTokenFetchBtn = el("relay-token-fetch-btn");
    if (relayTokenFetchBtn) {
      relayTokenFetchBtn.addEventListener("click", () => fetchRelayToken(false));
    }
    const relayTokenCopyBtn = el("relay-token-copy-btn");
    if (relayTokenCopyBtn) relayTokenCopyBtn.addEventListener("click", copyRelayToken);
    const relayTokenRotateBtn = el("relay-token-rotate-btn");
    if (relayTokenRotateBtn) {
      relayTokenRotateBtn.addEventListener("click", () => fetchRelayToken(true));
    }
    const relayRefreshBtn = el("relay-refresh-btn");
    if (relayRefreshBtn) relayRefreshBtn.addEventListener("click", loadRelayStatus);

    document.addEventListener("keydown", (ev) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        if (state.cmdOpen) closeCmdPalette();
        else openCmdPalette();
        return;
      }
      if (
        ev.key === "/" &&
        !state.cmdOpen &&
        !state.trend.open &&
        !state.compareOpen &&
        !state.relay.open
      ) {
        const active = document.activeElement;
        const tag = active && active.tagName ? active.tagName.toUpperCase() : "";
        if (!["INPUT", "TEXTAREA", "SELECT"].includes(tag)) {
          ev.preventDefault();
          openCmdPalette();
          return;
        }
      }
      if (ev.key === "Escape") {
        if (state.cmdOpen) closeCmdPalette();
        else if (state.gpuComboboxes.some((cb) => cb.isOpen())) closeAllGpuComboboxes();
        else if (state.relay.open) closeRelayDrawer();
        else if (state.compareOpen) closeCompareDrawer();
        else if (state.trend.open) closeTrend();
      }
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    applyTheme(readSavedTheme(), false);
    state.healthExpanded = readSavedHealthExpanded();
    syncHealthCollapse();
    syncDurationSlider(state.runtimeMinutes);
    bindEvents();
    syncStickySidebarOffset();
    if (typeof window.addEventListener === "function") {
      window.addEventListener("resize", syncStickySidebarOffset);
    }
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        state.generation.offers++;
        renderOffers({ runtime_minutes: state.runtimeMinutes });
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

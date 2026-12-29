(() => {
  "use strict";

  const RADAR_LOOPBACK_ORIGIN = "http://127.0.0.1:8765";
  const SYNC_ENDPOINT = `${RADAR_LOOPBACK_ORIGIN}/api/v1/auth/sync`;
  const STATUS_ENDPOINT = `${RADAR_LOOPBACK_ORIGIN}/api/v1/auth/status`;
  const DEFAULT_ACCOUNT_ALIAS = "relay-default";
  const MAX_COOKIES = 32;
  const MAX_HEADERS = 8;
  const MAX_VALUE_LEN = 4096;

  const PROVIDERS = Object.freeze([
    Object.freeze({
      provider: "autodl",
      displayName: "AutoDL",
      allowedHosts: Object.freeze(["autodl.com", "www.autodl.com"]),
      consoleUrl: "https://www.autodl.com/market/list",
      rawAuthorization: true,
    }),
    Object.freeze({
      provider: "gpushare",
      displayName: "恒源云",
      allowedHosts: Object.freeze(["gpushare.com", "www.gpushare.com"]),
      consoleUrl: "https://gpushare.com/",
      cookieAllowlist: Object.freeze(["gpu_share_token", "xsrf-token"]),
    }),
    Object.freeze({
      provider: "suanjiayun",
      displayName: "算家云",
      allowedHosts: Object.freeze([
        "suanjiayun.com",
        "www.suanjiayun.com",
        "gpugeek.com",
        "www.gpugeek.com",
      ]),
      consoleUrl: "https://suanjiayun.com/",
    }),
    Object.freeze({
      provider: "virtaicloud",
      displayName: "趋动云",
      allowedHosts: Object.freeze(["virtaicloud.com", "www.virtaicloud.com"]),
      consoleUrl: "https://virtaicloud.com/",
    }),
  ]);

  const ALLOWED_HEADER_NAMES = new Set([
    "authorization",
    "x-token",
    "x-auth-token",
    "token",
  ]);

  const SAFE_STORAGE_KEYS = new Set([
    "token",
    "access_token",
    "auth_token",
    "authorization",
    "jwt",
    "bearer_token",
    "x-token",
    "x-auth-token",
  ]);

  const ALIAS_RE = /^[A-Za-z0-9_.:-]{1,64}$/;

  function isPrintableAscii(str) {
    if (typeof str !== "string" || !str.length) return false;
    for (let i = 0; i < str.length; i++) {
      const code = str.charCodeAt(i);
      if (code < 32 || code > 126) return false;
    }
    return true;
  }

  function normalizeDomain(rawDomain) {
    if (typeof rawDomain !== "string") return "";
    return rawDomain.trim().replace(/^\.+/, "").toLowerCase();
  }

  function matchProviderFromUrl(rawUrl) {
    if (typeof rawUrl !== "string" || !rawUrl.trim()) return null;
    let parsed;
    try {
      parsed = new URL(rawUrl);
    } catch {
      return null;
    }
    if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.port) {
      return null;
    }
    const host = parsed.hostname.toLowerCase();
    for (const spec of PROVIDERS) {
      if (spec.allowedHosts.includes(host)) {
        return {
          provider: spec.provider,
          displayName: spec.displayName,
          allowedHosts: spec.allowedHosts,
          consoleUrl: spec.consoleUrl,
          rawAuthorization: Boolean(spec.rawAuthorization),
          cookieAllowlist: spec.cookieAllowlist || null,
          sourceOrigin: `https://${host}`,
          host,
        };
      }
    }
    return null;
  }

  function filterProviderCookies(rawCookies, allowedHosts, allowedCookieNames = null) {
    if (!Array.isArray(rawCookies) || !Array.isArray(allowedHosts)) return [];
    const allowed = new Set(allowedHosts.map((h) => String(h).toLowerCase()));
    const allowNames =
      Array.isArray(allowedCookieNames) && allowedCookieNames.length > 0
        ? new Set(allowedCookieNames.map((n) => String(n).toLowerCase()))
        : null;
    const result = [];
    const seen = new Set();
    for (const item of rawCookies) {
      if (!item || typeof item !== "object") continue;
      const name = typeof item.name === "string" ? item.name.trim() : "";
      const value = typeof item.value === "string" ? item.value : "";
      const domain = normalizeDomain(item.domain);
      const path = typeof item.path === "string" && item.path.startsWith("/") ? item.path : "/";
      if (!name || name.length > 128 || /[;=\r\n]/.test(name) || !isPrintableAscii(name)) {
        continue;
      }
      if (allowNames && !allowNames.has(name.toLowerCase())) {
        continue;
      }
      if (!value || value.length > MAX_VALUE_LEN || /[\r\n]/.test(value) || !isPrintableAscii(value)) {
        continue;
      }
      if (!allowed.has(domain)) continue;
      if (/[\r\n]/.test(path) || !isPrintableAscii(path)) continue;
      const dedupeKey = `${domain}|${path}|${name}`;
      if (seen.has(dedupeKey)) continue;
      seen.add(dedupeKey);
      result.push({ name, value, domain, path });
      if (result.length >= MAX_COOKIES) break;
    }
    return result;
  }

  function sanitizeAuthHeaders(rawHeaders) {
    const out = {};
    if (!rawHeaders || typeof rawHeaders !== "object") return out;
    let count = 0;
    for (const [k, v] of Object.entries(rawHeaders)) {
      const name = String(k).trim().toLowerCase();
      if (!ALLOWED_HEADER_NAMES.has(name)) continue;
      if (typeof v !== "string") continue;
      const val = v.trim();
      if (!val || val.length > MAX_VALUE_LEN || /[\r\n]/.test(val) || !isPrintableAscii(val)) {
        continue;
      }
      out[name] = val;
      count += 1;
      if (count >= MAX_HEADERS) break;
    }
    return out;
  }

  function parseDocumentCookieString(rawCookieStr, host) {
    if (typeof rawCookieStr !== "string" || !rawCookieStr.trim() || !host) return [];
    const out = [];
    for (const part of rawCookieStr.split(";")) {
      const idx = part.indexOf("=");
      if (idx <= 0) continue;
      const name = part.slice(0, idx).trim();
      const value = part.slice(idx + 1).trim();
      if (name && value) {
        out.push({ name, value, domain: host, path: "/" });
      }
    }
    return out;
  }

  function extractSpaAuthHeadersFromStorage(storageEntries, options = {}) {
    const rawAuthorization = Boolean(options && options.rawAuthorization);
    const raw = {};
    if (!Array.isArray(storageEntries)) return raw;
    for (const entry of storageEntries) {
      if (!Array.isArray(entry) || entry.length < 2) continue;
      const key = String(entry[0] || "").trim().toLowerCase();
      let val = typeof entry[1] === "string" ? entry[1].trim() : "";
      if (val.length >= 2 && val.startsWith('"') && val.endsWith('"')) {
        val = val.slice(1, -1).trim();
      }
      if (!SAFE_STORAGE_KEYS.has(key) || !val || val.length > MAX_VALUE_LEN) continue;
      if (!isPrintableAscii(val) || /[\r\n]/.test(val)) continue;
      if (key === "authorization") {
        raw.authorization = val;
      } else if (key === "x-token" || key === "x-auth-token") {
        raw[key] = val;
      } else if (!raw.authorization) {
        if (rawAuthorization) {
          raw.authorization = val.toLowerCase().startsWith("bearer ") ? val.slice(7).trim() : val;
        } else {
          raw.authorization = val.toLowerCase().startsWith("bearer ") ? val : `Bearer ${val}`;
        }
      }
    }
    return sanitizeAuthHeaders(raw);
  }

  function normalizeAccountAlias(alias) {
    const cleaned = typeof alias === "string" ? alias.trim() : "";
    if (!cleaned) return DEFAULT_ACCOUNT_ALIAS;
    if (cleaned === "public" || !ALIAS_RE.test(cleaned)) {
      throw new Error("账号别名不合法（仅允许字母/数字/_.:-，且不可为 public）");
    }
    return cleaned;
  }

  async function syncRelaySession({
    provider,
    accountAlias,
    sourceOrigin,
    cookies,
    headers,
    pairingToken,
    fetchImpl,
  }) {
    const token = typeof pairingToken === "string" ? pairingToken.trim() : "";
    if (!token) {
      return { ok: false, status: 0, error: "请先填写并保存本机配对口令" };
    }
    const spec = PROVIDERS.find((p) => p.provider === provider);
    if (!spec) {
      return { ok: false, status: 0, error: "当前网站不在已登记的 T2 平台白名单中" };
    }
    const matched = matchProviderFromUrl(sourceOrigin);
    if (!matched || matched.provider !== spec.provider) {
      return { ok: false, status: 0, error: "来源域名校验失败" };
    }
    let safeAlias;
    try {
      safeAlias = normalizeAccountAlias(accountAlias);
    } catch (err) {
      return { ok: false, status: 0, error: err.message };
    }
    const safeCookies = filterProviderCookies(
      cookies || [],
      spec.allowedHosts,
      spec.cookieAllowlist || null
    );
    const safeHeaders = sanitizeAuthHeaders(headers || {});
    if (safeCookies.length === 0 && Object.keys(safeHeaders).length === 0) {
      return {
        ok: false,
        status: 0,
        error: "未检测到登录态 Cookie 或认证令牌，请先在该平台页面完成登录后再点击同步",
      };
    }

    const doFetch = fetchImpl || globalThis.fetch;
    let resp;
    try {
      resp = await doFetch(SYNC_ENDPOINT, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Radar-Relay-Token": token,
        },
        body: JSON.stringify({
          provider: spec.provider,
          account_alias: safeAlias,
          source_origin: matched.sourceOrigin,
          cookies: safeCookies,
          headers: safeHeaders,
        }),
      });
    } catch {
      return {
        ok: false,
        status: 0,
        error: "无法连接本机 GPU Radar（127.0.0.1:8765），请确认后端服务已启动",
      };
    }

    let body = null;
    try {
      body = await resp.json();
    } catch {
      body = null;
    }

    if (!resp.ok) {
      const detail =
        body && typeof body.detail === "string"
          ? body.detail
          : resp.status === 401
            ? "配对口令无效或已轮换，请从本机看板重新复制"
            : `同步被拒绝 (HTTP ${resp.status})`;
      return { ok: false, status: resp.status, error: detail, data: body };
    }
    return {
      ok: true,
      status: resp.status,
      data: body,
      cookieCount: safeCookies.length,
      headerNames: Object.keys(safeHeaders),
    };
  }

  async function fetchLocalRelayStatus(fetchImpl) {
    const doFetch = fetchImpl || globalThis.fetch;
    try {
      const resp = await doFetch(STATUS_ENDPOINT, { method: "GET" });
      if (!resp.ok) {
        return { ok: false, status: resp.status, error: `本机服务返回 HTTP ${resp.status}` };
      }
      const data = await resp.json();
      return { ok: true, status: resp.status, data };
    } catch {
      return {
        ok: false,
        status: 0,
        error: "本机 GPU Radar (127.0.0.1:8765) 未运行",
      };
    }
  }

  async function resolveStoreIdForTab(tab) {
    if (tab && tab.cookieStoreId) return tab.cookieStoreId;
    if (tab && typeof tab.id === "number" && chrome.cookies && chrome.cookies.getAllCookieStores) {
      try {
        const stores = await chrome.cookies.getAllCookieStores();
        const found = stores.find((s) => Array.isArray(s.tabIds) && s.tabIds.includes(tab.id));
        if (found && found.id) return found.id;
      } catch {
        // Fallback to default store
      }
    }
    return undefined;
  }

  async function collectCookiesForTab(tab, matched) {
    const apiCookies = [];
    const storeId = await resolveStoreIdForTab(tab);
    const storeOpt = storeId ? { storeId } : {};
    if (tab && typeof tab.url === "string" && tab.url) {
      try {
        apiCookies.push(...(await chrome.cookies.getAll({ url: tab.url, ...storeOpt })));
      } catch {
        // Ignore and continue with domain/document fallback
      }
      try {
        apiCookies.push(
          ...(await chrome.cookies.getAll({ url: tab.url, partitionKey: {}, ...storeOpt }))
        );
      } catch {
        // Older Chrome without partitionKey support
      }
    }
    for (const host of matched.allowedHosts) {
      try {
        apiCookies.push(...(await chrome.cookies.getAll({ domain: host, ...storeOpt })));
      } catch {
        // Ignore host query failure
      }
      try {
        apiCookies.push(
          ...(await chrome.cookies.getAll({ domain: host, partitionKey: {}, ...storeOpt }))
        );
      } catch {
        // Older Chrome without partitionKey support
      }
    }
    const all = [...apiCookies];
    if (tab && typeof tab.id === "number") {
      try {
        const res = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: () => (typeof document.cookie === "string" ? document.cookie : ""),
        });
        const rawDocCookie = Array.isArray(res) && res[0] ? res[0].result : "";
        all.push(...parseDocumentCookieString(rawDocCookie, matched.host));
      } catch {
        // Ignore if tab scripting is unavailable
      }
    }
    return {
      chromeCookieCount: apiCookies.length,
      cookies: filterProviderCookies(all, matched.allowedHosts, matched.cookieAllowlist || null),
    };
  }

  async function collectSpaTokensFromTab(tabId, options = {}) {
    try {
      const results = await chrome.scripting.executeScript({
        target: { tabId },
        func: (allowKeys) => {
          const allow = new Set(allowKeys);
          const entries = [];
          for (const store of [window.localStorage, window.sessionStorage]) {
            if (!store) continue;
            try {
              for (let i = 0; i < store.length; i++) {
                const k = store.key(i);
                if (!k) continue;
                if (allow.has(k.trim().toLowerCase())) {
                  const v = store.getItem(k);
                  if (typeof v === "string" && v.trim()) entries.push([k, v]);
                }
              }
            } catch {
              // Ignore inaccessible storage
            }
          }
          return entries;
        },
        args: [Array.from(SAFE_STORAGE_KEYS)],
      });
      const first = Array.isArray(results) && results[0] ? results[0].result : [];
      return extractSpaAuthHeadersFromStorage(first, options);
    } catch {
      return {};
    }
  }

  if (typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.onMessage) {
    chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
      if (!message || typeof message !== "object") return false;
      if (message.action === "GET_STATUS") {
        fetchLocalRelayStatus().then(sendResponse);
        return true;
      }
      if (message.action === "SYNC_ACTIVE_TAB") {
        (async () => {
          const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
          const tab = tabs && tabs[0];
          const matched = matchProviderFromUrl(tab && tab.url);
          if (!matched) {
            sendResponse({
              ok: false,
              status: 0,
              error: "当前标签页不是已登记的 T2 平台，请先打开并登录目标算力平台",
            });
            return;
          }
          const stored = await chrome.storage.local.get(["pairingToken", "accountAlias"]);
          const pairingToken =
            typeof message.pairingToken === "string" && message.pairingToken.trim()
              ? message.pairingToken.trim()
              : stored.pairingToken || "";
          const accountAlias =
            typeof message.accountAlias === "string" && message.accountAlias.trim()
              ? message.accountAlias.trim()
              : stored.accountAlias || DEFAULT_ACCOUNT_ALIAS;
          const { chromeCookieCount, cookies } = await collectCookiesForTab(tab, matched);
          const headers =
            typeof tab.id === "number"
              ? await collectSpaTokensFromTab(tab.id, {
                  rawAuthorization: matched.rawAuthorization,
                })
              : {};
          const res = await syncRelaySession({
            provider: matched.provider,
            accountAlias,
            sourceOrigin: matched.sourceOrigin,
            cookies,
            headers,
            pairingToken,
          });
          if (res && typeof res === "object") {
            res.chromeCookieCount = chromeCookieCount;
          }
          sendResponse(res);
        })().catch(() => {
          sendResponse({ ok: false, status: 0, error: "读取会话失败，请刷新目标页面后重试" });
        });
        return true;
      }
      return false;
    });
  }

  globalThis.__GPU_RADAR_RELAY__ = Object.freeze({
    RADAR_LOOPBACK_ORIGIN,
    SYNC_ENDPOINT,
    STATUS_ENDPOINT,
    PROVIDERS,
    matchProviderFromUrl,
    filterProviderCookies,
    parseDocumentCookieString,
    sanitizeAuthHeaders,
    extractSpaAuthHeadersFromStorage,
    normalizeAccountAlias,
    syncRelaySession,
    fetchLocalRelayStatus,
  });
})();

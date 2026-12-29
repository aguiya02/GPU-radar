(() => {
  "use strict";

  const PROVIDER_HOSTS = [
    { provider: "autodl", name: "AutoDL", hosts: ["autodl.com", "www.autodl.com"] },
    { provider: "gpushare", name: "恒源云", hosts: ["gpushare.com", "www.gpushare.com"] },
    {
      provider: "suanjiayun",
      name: "算家云",
      hosts: ["suanjiayun.com", "www.suanjiayun.com", "gpugeek.com", "www.gpugeek.com"],
    },
    { provider: "virtaicloud", name: "趋动云", hosts: ["virtaicloud.com", "www.virtaicloud.com"] },
  ];

  const STATUS_LABELS = {
    active: { text: "监控中", cls: "pill-ok" },
    synced_standby: { text: "已同步(待挂载)", cls: "pill-warn" },
    circuit_open: { text: "熔断暂停", cls: "pill-err" },
    unconfigured: { text: "未接力", cls: "pill-muted" },
  };

  const el = (id) => document.getElementById(id);

  function node(tag, className, text) {
    const n = document.createElement(tag);
    if (className) n.className = className;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function matchTabUrl(rawUrl) {
    if (typeof rawUrl !== "string" || !rawUrl) return null;
    try {
      const parsed = new URL(rawUrl);
      if (parsed.protocol !== "https:") return null;
      const host = parsed.hostname.toLowerCase();
      for (const spec of PROVIDER_HOSTS) {
        if (spec.hosts.includes(host)) {
          return { ...spec, origin: `https://${host}` };
        }
      }
    } catch {
      return null;
    }
    return null;
  }

  function showFeedback(text, kind) {
    const box = el("sync-feedback");
    if (!box) return;
    box.textContent = text;
    box.className = `feedback ${kind === "ok" ? "ok" : "err"}`;
  }

  function renderStatusList(resp) {
    const connPill = el("radar-conn-pill");
    const list = el("provider-status-list");
    if (!list) return;
    list.replaceChildren();

    if (!resp || !resp.ok || !resp.data) {
      if (connPill) {
        connPill.textContent = "本机未连接";
        connPill.className = "pill pill-err";
      }
      list.appendChild(
        node("li", "status-empty", (resp && resp.error) || "请先启动本机 GPU Radar (127.0.0.1:8765)")
      );
      return;
    }

    if (connPill) {
      connPill.textContent = resp.data.keyring_available ? "本机已连接" : "钥匙串不可用";
      connPill.className = `pill ${resp.data.keyring_available ? "pill-ok" : "pill-warn"}`;
    }

    const providers = Array.isArray(resp.data.providers) ? resp.data.providers : [];
    if (!providers.length) {
      list.appendChild(node("li", "status-empty", "无已登记的 T2 平台"));
      return;
    }

    providers.forEach((item) => {
      const row = node("li", "status-row");
      const left = node("div");
      left.appendChild(node("div", "status-name", item.display_name || item.provider));
      const subParts = [];
      if (item.synced_at) subParts.push(`已同步`);
      if (item.cookie_count > 0) subParts.push(`${item.cookie_count} Cookie`);
      if (Array.isArray(item.header_names) && item.header_names.length) {
        subParts.push(`头:${item.header_names.join(",")}`);
      }
      if (item.last_error_reason) subParts.push(`熔断:${item.last_error_reason}`);
      left.appendChild(node("div", "status-sub num", subParts.join(" · ") || "参考区直达"));
      row.appendChild(left);

      const meta = STATUS_LABELS[item.status] || STATUS_LABELS.unconfigured;
      row.appendChild(node("span", `pill ${meta.cls}`, meta.text));
      list.appendChild(row);
    });
  }

  async function refreshStatus() {
    const resp = await chrome.runtime.sendMessage({ action: "GET_STATUS" });
    renderStatusList(resp);
  }

  async function init() {
    const stored = await chrome.storage.local.get(["pairingToken", "accountAlias"]);
    const tokenInput = el("pairing-token-input");
    const aliasInput = el("account-alias-input");
    if (tokenInput && stored.pairingToken) tokenInput.value = stored.pairingToken;
    if (aliasInput && stored.accountAlias) aliasInput.value = stored.accountAlias;

    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    const tab = tabs && tabs[0];
    const matched = matchTabUrl(tab && tab.url);
    const badge = el("tab-provider-badge");
    const originText = el("tab-origin-text");
    const syncBtn = el("sync-btn");

    if (matched) {
      if (badge) {
        badge.textContent = matched.name;
        badge.className = "pill pill-ok";
      }
      if (originText) originText.textContent = `${matched.origin}（已识别为 T2 只读平台）`;
      if (syncBtn) syncBtn.disabled = false;
    } else {
      if (badge) {
        badge.textContent = "非 T2 平台";
        badge.className = "pill pill-muted";
      }
      if (originText) {
        originText.textContent = "请先在 Chrome 打开并登录 AutoDL / 恒源云 / 算家云 / 趋动云";
      }
      if (syncBtn) syncBtn.disabled = true;
    }

    el("toggle-token-btn")?.addEventListener("click", () => {
      if (!tokenInput) return;
      const hidden = tokenInput.type === "password";
      tokenInput.type = hidden ? "text" : "password";
      el("toggle-token-btn").textContent = hidden ? "隐藏" : "显示";
    });

    el("save-token-btn")?.addEventListener("click", async () => {
      const pairingToken = (tokenInput?.value || "").trim();
      const accountAlias = (aliasInput?.value || "").trim() || "relay-default";
      await chrome.storage.local.set({ pairingToken, accountAlias });
      showFeedback(pairingToken ? "本地配对口令已保存" : "已清空配对口令", "ok");
    });

    el("refresh-status-btn")?.addEventListener("click", () => {
      refreshStatus();
    });

    syncBtn?.addEventListener("click", async () => {
      syncBtn.disabled = true;
      syncBtn.textContent = "同步中...";
      try {
        const pairingToken = (tokenInput?.value || "").trim();
        const accountAlias = (aliasInput?.value || "").trim() || "relay-default";
        if (pairingToken) {
          await chrome.storage.local.set({ pairingToken, accountAlias });
        }
        const resp = await chrome.runtime.sendMessage({
          action: "SYNC_ACTIVE_TAB",
          pairingToken,
          accountAlias,
        });
        if (resp && resp.ok) {
          const probe = resp.data && resp.data.probe_status ? ` · ${resp.data.probe_status}` : "";
          const apiTag =
            typeof resp.chromeCookieCount === "number" ? `(API:${resp.chromeCookieCount})` : "";
          showFeedback(
            `已同步 ${resp.data?.display_name || ""} 只读会话（${resp.cookieCount} Cookie${apiTag} / ${(resp.headerNames || []).length} 头${probe}），可关闭当前网页。`,
            "ok"
          );
          await refreshStatus();
        } else {
          showFeedback((resp && resp.error) || "同步失败", "err");
        }
      } finally {
        syncBtn.disabled = !matched;
        syncBtn.textContent = "同步到 GPU Radar";
      }
    });

    await refreshStatus();
  }

  document.addEventListener("DOMContentLoaded", () => {
    init().catch(() => {
      showFeedback("初始化失败，请重新打开扩展弹窗", "err");
    });
  });
})();

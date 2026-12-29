import json
import shutil
import subprocess
from pathlib import Path

import pytest

RELAY_DIR = Path(__file__).resolve().parents[1] / "browser-relay"


def test_browser_relay_manifest_minimal_permissions_and_safety() -> None:
    manifest = json.loads((RELAY_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert set(manifest["permissions"]) == {"cookies", "activeTab", "scripting", "storage"}
    assert "content_scripts" not in manifest
    assert "<all_urls>" not in manifest["host_permissions"]
    expected_hosts = {
        "https://autodl.com/*",
        "https://www.autodl.com/*",
        "https://gpushare.com/*",
        "https://www.gpushare.com/*",
        "http://127.0.0.1:8765/*",
    }
    assert set(manifest["host_permissions"]) == expected_hosts
    assert manifest["content_security_policy"]["extension_pages"] == (
        "script-src 'self'; object-src 'self';"
    )

    for filename in ("popup.html", "popup.css", "popup.js", "background.js"):
        content = (RELAY_DIR / filename).read_text(encoding="utf-8")
        assert "innerHTML" not in content
        assert "eval(" not in content
        assert "new Function" not in content
        assert "@import" not in content

    node = shutil.which("node")
    if node:
        for script in ("background.js", "popup.js"):
            proc = subprocess.run(  # noqa: S603
                [node, "--check", str(RELAY_DIR / script)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert proc.returncode == 0, f"node --check failed for {script}: {proc.stderr}"


def test_browser_relay_background_filtering_and_sync_in_node() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    harness = r"""
const fs = require("fs");
const vm = require("vm");

const sandbox = { URL, Set, Map, Array, Object, String, Number, JSON, Error, Promise };
sandbox.globalThis = sandbox;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox);
const api = sandbox.__GPU_RADAR_RELAY__;

// 1. Provider URL allowlist checks
if (api.matchProviderFromUrl("https://www.autodl.com/market/list")?.provider !== "autodl") {
  throw new Error("autodl not matched");
}
if (api.matchProviderFromUrl("https://gpushare.com/store")?.provider !== "gpushare") {
  throw new Error("gpushare not matched");
}
if (api.matchProviderFromUrl("https://suanjiayun.com/") !== null) {
  throw new Error("suanjiayun graduated to T1 and must not be in T2 relay list");
}
if (api.matchProviderFromUrl("https://virtaicloud.com/") !== null) {
  throw new Error("virtaicloud discontinued and must not be in T2 relay list");
}
for (const bad of [
  "http://www.autodl.com/market/list",
  "https://autodl.com.evil.example/",
  "https://user:pass@www.autodl.com/",
  "https://www.autodl.com:8443/",
  "https://example.com/",
]) {
  if (api.matchProviderFromUrl(bad) !== null) throw new Error("Must reject URL: " + bad);
}

// 2. Cookie domain isolation & injection filtering
const cookies = api.filterProviderCookies(
  [
    { name: "sid", value: "tok_ok_1", domain: ".www.autodl.com", path: "/" },
    { name: "foreign", value: "steal", domain: "evil.example", path: "/" },
    { name: "bad;name", value: "x", domain: "autodl.com", path: "/" },
    { name: "crlf", value: "a\r\nb", domain: "autodl.com", path: "/" },
    { name: "sid", value: "dup", domain: "www.autodl.com", path: "/" },
  ],
  ["autodl.com", "www.autodl.com"]
);
if (cookies.length !== 1 || cookies[0].name !== "sid" || cookies[0].domain !== "www.autodl.com") {
  throw new Error("Cookie filtering failed: " + JSON.stringify(cookies));
}
const gpushareSpec = api.matchProviderFromUrl("https://gpushare.com/store");
const gpushareCookies = api.filterProviderCookies(
  [
    { name: "gpu_share_token", value: "jwt_ok", domain: ".gpushare.com", path: "/" },
    { name: "user_info", value: "huge_pii_blob", domain: "gpushare.com", path: "/" },
    { name: "_ga", value: "track", domain: ".gpushare.com", path: "/" },
  ],
  gpushareSpec.allowedHosts,
  gpushareSpec.cookieAllowlist
);
if (gpushareCookies.length !== 1 || gpushareCookies[0].name !== "gpu_share_token") {
  throw new Error("gpushare cookie allowlist failed: " + JSON.stringify(gpushareCookies));
}

// 3. Header & SPA storage allowlist checks
const spaHeaders = api.extractSpaAuthHeadersFromStorage([
  ["user_email", "ignore@example.com"],
  ["token", '"jwt-sample-123"'],
  ["x-token", "xt-456"],
]);
if (spaHeaders.authorization !== "Bearer jwt-sample-123" || spaHeaders["x-token"] !== "xt-456") {
  throw new Error("SPA header extraction failed: " + JSON.stringify(spaHeaders));
}
const rawSpaHeaders = api.extractSpaAuthHeadersFromStorage(
  [["token", '"raw-autodl-jwt"']],
  { rawAuthorization: true }
);
if (rawSpaHeaders.authorization !== "raw-autodl-jwt") {
  throw new Error("Raw SPA header extraction failed: " + JSON.stringify(rawSpaHeaders));
}
const cleanHeaders = api.sanitizeAuthHeaders({
  Authorization: "Bearer abc",
  Cookie: "must-drop=1",
  Host: "evil",
  "X-Custom-Bad": "drop",
});
if (Object.keys(cleanHeaders).join(",") !== "authorization") {
  throw new Error("Header allowlist failed: " + JSON.stringify(cleanHeaders));
}

// 4. Sync request contract: exact loopback URL, X-Radar-Relay-Token, error handling
(async () => {
  const missingTok = await api.syncRelaySession({
    provider: "autodl",
    sourceOrigin: "https://www.autodl.com",
    cookies,
    headers: {},
    pairingToken: "",
  });
  if (missingTok.ok) throw new Error("Empty pairing token must fail");

  let captured = null;
  const fakeFetch = async (url, opts) => {
    captured = { url, opts };
    return {
      ok: true,
      status: 200,
      json: async () => ({
        synced: true,
        provider: "autodl",
        display_name: "AutoDL",
        status: "synced_standby",
        probe_status: "standby",
      }),
    };
  };
  const okRes = await api.syncRelaySession({
    provider: "autodl",
    accountAlias: "acct-1",
    sourceOrigin: "https://www.autodl.com",
    cookies,
    headers: cleanHeaders,
    pairingToken: "pair-secret-xyz",
    fetchImpl: fakeFetch,
  });
  if (!okRes.ok || captured.url !== "http://127.0.0.1:8765/api/v1/auth/sync") {
    throw new Error("Sync failed: " + JSON.stringify({ okRes, captured }));
  }
  if (captured.opts.headers["X-Radar-Relay-Token"] !== "pair-secret-xyz") {
    throw new Error("Pairing token header missing");
  }
  const sentBody = JSON.parse(captured.opts.body);
  if (
    sentBody.provider !== "autodl" ||
    sentBody.account_alias !== "acct-1" ||
    sentBody.cookies.length !== 1 ||
    sentBody.headers.authorization !== "Bearer abc"
  ) {
    throw new Error("Unexpected sync payload: " + captured.opts.body);
  }

  // document.cookie fallback parser extracts non-HttpOnly cookies cleanly
  const parsedDoc = api.parseDocumentCookieString("a=1; token=abc=def; bad", "www.autodl.com");
  if (parsedDoc.length !== 2 || parsedDoc[1].value !== "abc=def") {
    throw new Error("document.cookie parse failed: " + JSON.stringify(parsedDoc));
  }

  const unauthRes = await api.syncRelaySession({
    provider: "autodl",
    sourceOrigin: "https://www.autodl.com",
    cookies,
    headers: {},
    pairingToken: "wrong",
    fetchImpl: async () => ({
      ok: false,
      status: 401,
      json: async () => ({ detail: "Invalid relay pairing token" }),
    }),
  });
  if (unauthRes.ok || unauthRes.status !== 401) {
    throw new Error("401 handling failed: " + JSON.stringify(unauthRes));
  }

  process.stdout.write("RELAY_BG_OK");
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(  # noqa: S603
        [node, "-e", harness, str(RELAY_DIR / "background.js")],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Relay background harness failed: {proc.stderr}"
    assert proc.stdout.strip() == "RELAY_BG_OK"

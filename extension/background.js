// Veil service worker: the only part of the extension that talks to the local companion.
// Content scripts run with the page's origin; routing through here keeps the companion's CORS
// policy strict (only chrome-extension:// origins) and keeps the vault off the page.

const DEFAULTS = { companion: "http://127.0.0.1:8765", enabled: true, alwaysReview: false };
// One source of truth for which sites Veil covers: the same adapters the page scripts use.
importScripts("sites.js"); /* global VEIL_SITES */
const SITE_HOSTS = {}, EXTRA_HOSTS = [];
for (const [key, s] of Object.entries(VEIL_SITES)) {
  for (const h of s.hosts) SITE_HOSTS[h] = key;
  for (const h of s.extraHosts || []) EXTRA_HOSTS.push([h, key]);
}
// host -> site key; also matches subdomains of a site's extra hosts (e.g. files.oaiusercontent.com)
function siteForHost(host) {
  if (SITE_HOSTS[host]) return SITE_HOSTS[host];
  const hit = EXTRA_HOSTS.find(([h]) => host === h || host.endsWith("." + h));
  return hit ? hit[1] : null;
}
const hostOf = u => { try { return new URL(u).host; } catch { return ""; } };
const urlPattern = h => (/^(localhost|127\.0\.0\.1)(:|$)/.test(h) ? "http://" : "https://") + h + "/*";

async function settings() {
  return { ...DEFAULTS, ...(await chrome.storage.local.get(Object.keys(DEFAULTS))) };
}

async function companion(path, opts = {}) {
  const { companion: base } = await settings();
  const r = await fetch(base + path, opts);
  if (!r.ok) throw new Error(`companion ${r.status}: ${(await r.text()).slice(0, 200)}`);
  const ct = r.headers.get("content-type") || "";
  return ct.includes("json") ? r.json() : r.arrayBuffer();
}
const post = (path, body) => companion(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });

function b64ToBytes(b64) { const s = atob(b64); const a = new Uint8Array(s.length); for (let i = 0; i < s.length; i++) a[i] = s.charCodeAt(i); return a; }
function bytesToB64(buf) { let s = ""; const a = new Uint8Array(buf); for (let i = 0; i < a.length; i += 0x8000) s += String.fromCharCode.apply(null, a.subarray(i, i + 0x8000)); return btoa(s); }

// ------------------------------------------------------------------ per-tab state for the side panel
async function tabState(tabId) {
  const k = "tab:" + tabId;
  return (await chrome.storage.session.get(k))[k] || { turns: [], audit: { checked: 0, leaks: 0, incidents: [] } };
}
async function saveTab(tabId, st) { await chrome.storage.session.set({ ["tab:" + tabId]: st }); }

let healthy = null;
let tokenTypes = null; // from the companion's active policy (built-in + organisation-specific types)
async function health() {
  try { const r = await companion("/v1/health"); tokenTypes = r.token_types || tokenTypes; healthy = true; } catch { healthy = false; }
  await badge();
  return healthy;
}
async function badge(tabId) {
  const s = await settings();
  let text = "ON", color = "#1f5f5b";
  if (!s.enabled) { text = "OFF"; color = "#888"; }
  else if (!healthy) { text = "!"; color = "#a3261d"; }
  if (tabId != null) {
    const st = await tabState(tabId);
    if (st.audit.leaks) { text = "LEAK"; color = "#a3261d"; }
  }
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
}

// ------------------------------------------------------------------ messages from content / popup / panel
chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  handle(msg, sender).then(reply, e => reply({ error: String(e && e.message || e) }));
  return true;
});

async function handle(msg, sender) {
  const tabId = sender.tab && sender.tab.id;
  switch (msg.type) {
    case "health": return { ok: await health(), settings: await settings(), token_types: tokenTypes };
    case "settings": return settings();
    case "setSettings": await chrome.storage.local.set(msg.values); await badge(); return settings();
    case "redact": return post("/v1/redact", { text: msg.text, site: msg.site, allow_values: msg.allow || [], extra_values: msg.extra || [] });
    case "redactFile": {
      const fd = new FormData();
      fd.append("file", new Blob([b64ToBytes(msg.b64)]), msg.name);
      fd.append("site", msg.site);
      fd.append("extra", JSON.stringify(msg.extra || []));
      return companion("/v1/redact-file", { method: "POST", body: fd });
    }
    case "guard": return post("/v1/guard", { site: msg.site, text: msg.text });
    case "tokens": return post("/v1/tokens", { tokens: msg.tokens, site: msg.site });
    case "rehydrate": return post("/v1/rehydrate", { text: msg.text, site: msg.site });
    case "rehydrateFile": {
      const fd = new FormData();
      fd.append("file", new Blob([b64ToBytes(msg.b64)]), msg.name);
      fd.append("site", msg.site);
      const buf = await companion("/v1/rehydrate-file", { method: "POST", body: fd });
      return { b64: bytesToB64(buf) };
    }
    case "turn": { // content script reports a finished turn (original / sent / received)
      const st = await tabState(tabId);
      const i = st.turns.findIndex(t => t.id === msg.turn.id);
      if (i >= 0) st.turns[i] = { ...st.turns[i], ...msg.turn }; else st.turns.push(msg.turn);
      st.turns = st.turns.slice(-30);
      await saveTab(tabId, st);
      if (msg.log) {
        try { await post("/v1/ext/log", msg.log); } catch (e) { console.warn("veil log failed", e); }
      }
      chrome.runtime.sendMessage({ type: "panelRefresh", tabId }).catch(() => {});
      return { ok: true };
    }
    case "tabState": return tabState(msg.tabId ?? tabId);
    case "clearTab": await saveTab(msg.tabId, { turns: [], audit: { checked: 0, leaks: 0, incidents: [] } }); return { ok: true };
    case "openPanel": await chrome.sidePanel.open({ tabId: msg.tabId }); return { ok: true };
  }
  return { error: "unknown message " + msg.type };
}

// ------------------------------------------------------------------ independent network audit
// Observes every request body the browser sends to the chat site (page JS cannot hide from this)
// and asks the companion's guard whether any raw vault value is inside. MV3 cannot block here;
// blocking happens earlier in the page, this is the proof/alarm layer.
const AUDIT_URLS = [...Object.keys(SITE_HOSTS).filter(h => !h.startsWith("127.")).map(urlPattern),
                    ...EXTRA_HOSTS.map(([h]) => "https://*." + h + "/*")];

chrome.webRequest.onBeforeRequest.addListener(details => {
  if (!["POST", "PUT", "PATCH"].includes(details.method) || !details.requestBody || details.tabId < 0) return;
  const parts = details.requestBody.raw || [];
  let size = 0; const chunks = [];
  for (const p of parts) if (p.bytes) { chunks.push(new Uint8Array(p.bytes)); size += p.bytes.byteLength; }
  let text = "";
  if (chunks.length) {
    const all = new Uint8Array(size); let o = 0; for (const c of chunks) { all.set(c, o); o += c.byteLength; }
    text = new TextDecoder("utf-8", { fatal: false }).decode(all.subarray(0, 4_000_000));
  } else if (details.requestBody.formData) {
    text = JSON.stringify(details.requestBody.formData);
  }
  if (!text) return;
  const site = siteForHost(hostOf(details.url));
  if (!site) return;
  auditBody(details.tabId, site, details.url, text);
}, { urls: AUDIT_URLS }, ["requestBody"]);

async function auditBody(tabId, site, url, text) {
  try {
    const r = await post("/v1/guard", { site, text, url });
    const st = await tabState(tabId);
    st.audit.checked += 1;
    if (!r.passed) {
      st.audit.leaks += 1;
      st.audit.incidents.push({ ts: Date.now(), url: url.replace(/\?.*/, ""), findings: r.findings });
      chrome.tabs.sendMessage(tabId, { type: "leakAlert", findings: r.findings }).catch(() => {});
    }
    await saveTab(tabId, st);
    await badge(tabId);
  } catch (e) { /* companion offline: content script already fails closed */ }
}

// ------------------------------------------------------------------ downloads from the reply
// Files the assistant generates (e.g. code-interpreter CSV/XLSX) come back with tokens in them.
// Cancel the tokenised download, re-hydrate locally, save the real-value copy instead.
const REHYDRATABLE = /\.(csv|tsv|txt|md|json|xlsx|xlsm|docx|html)$/i;
const ours = new Set();
chrome.downloads.onCreated.addListener(async item => {
  if (ours.has(item.id)) return;
  const src = item.finalUrl || item.url || "";
  const ref = item.referrer || "";
  const site = siteForHost(hostOf(src)) || siteForHost(hostOf(ref));
  const fromSite = !!site;
  const name = (item.filename || src.split("/").pop() || "").split(/[\\/]/).pop();
  if (!fromSite || !REHYDRATABLE.test(name || src) || src.startsWith("data:") || src.startsWith("blob:")) return;
  const s = await settings();
  if (!s.enabled) return;
  try {
    await chrome.downloads.cancel(item.id);
    await chrome.downloads.erase({ id: item.id });
    const buf = await (await fetch(src, { credentials: "include" })).arrayBuffer();
    const r = await handle({ type: "rehydrateFile", b64: bytesToB64(buf), name, site }, {});
    const id = await chrome.downloads.download({ url: "data:application/octet-stream;base64," + r.b64, filename: name });
    ours.add(id);
  } catch (e) { console.warn("veil download rehydrate failed", e); }
});

chrome.runtime.onInstalled.addListener(async () => {
  await chrome.storage.local.set({ ...DEFAULTS, ...(await chrome.storage.local.get(Object.keys(DEFAULTS))) });
  chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: false }).catch(() => {});
  health();
});
chrome.runtime.onStartup.addListener(health);
setInterval(health, 20000);
health();

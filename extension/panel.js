const send = (type, extra = {}) => new Promise(r => chrome.runtime.sendMessage({ type, ...extra }, r));
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const hl = s => esc(s).replace(/\b[A-Z][A-Z0-9]{2,15}_\d{3,5}\b/g, t => `<span class="tok">${t}</span>`);
let tabId = null;

async function render() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  tabId = tab.id;
  const st = await send("tabState", { tabId });
  const a = st.audit;
  document.getElementById("audit").innerHTML = `<div class="audit ${a.leaks ? "bad" : ""}">Network audit: ${a.checked} outbound request(s) to this site checked against your vault — ${a.leaks ? `<b>${a.leaks} contained raw PII</b>` : "no raw PII found"}.</div>`;
  if (!st.turns.length) return;
  document.getElementById("list").innerHTML = st.turns.slice().reverse().map(t => `
    <div class="turn">
      <div class="sec"><div class="lbl"><i>A</i>What you wrote ${t.files && t.files.length ? `<span class="muted">+ ${t.files.map(esc).join(", ")}</span>` : ""}</div><pre>${esc(t.original)}</pre></div>
      <div class="sec"><div class="lbl"><i>B</i>What the site received ${t.model ? `<span class="muted">· ${esc(t.model)}</span>` : ""}</div><pre>${hl(t.wire || t.sent)}</pre></div>
      <div class="sec"><div class="lbl"><i>C</i>What you see</div>${t.shown ? `<pre>${esc(t.shown)}</pre>` : `<span class="muted">${t.status === "done" ? "(no reply)" : "waiting for the reply…"}</span>`}
        ${t.received ? `<details><summary class="muted">reply as the site sent it (tokens)</summary><pre>${hl(t.received)}</pre></details>` : ""}</div>
    </div>`).join("");
}
chrome.runtime.onMessage.addListener(m => { if (m.type === "panelRefresh") render(); });
chrome.tabs.onActivated.addListener(render);
document.getElementById("clear").onclick = async () => { await send("clearTab", { tabId }); location.reload(); };
render();
setInterval(render, 4000);

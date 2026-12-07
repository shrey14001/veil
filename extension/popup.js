const $ = id => document.getElementById(id);
const send = (type, extra = {}) => new Promise(r => chrome.runtime.sendMessage({ type, ...extra }, r));

(async () => {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const h = await send("health");
  const s = h.settings || {};
  $("enabled").checked = !!s.enabled;
  $("alwaysReview").checked = !!s.alwaysReview;
  const st = $("st"), t = $("stt");
  if (!s.enabled) { st.className = "st off"; t.textContent = "Protection is off"; }
  else if (!h.ok) { st.className = "st bad"; t.textContent = "Companion offline — sending is blocked"; $("offline").style.display = ""; }
  else t.textContent = "Protecting this browser";
  const ts = await send("tabState", { tabId: tab.id });
  $("turns").textContent = ts.turns.length;
  $("checked").textContent = ts.audit.checked;
  $("leaks").textContent = ts.audit.leaks;
  if (ts.audit.leaks) $("leaks").style.color = "#a3261d";

  for (const k of ["enabled", "alwaysReview"]) {
    $(k).onchange = async () => {
      const values = { [k]: $(k).checked };
      await send("setSettings", { values });
      chrome.tabs.sendMessage(tab.id, { type: "settingsChanged", settings: values }).catch(() => {});
    };
  }
  $("panel").onclick = async () => { await chrome.sidePanel.open({ tabId: tab.id }); window.close(); };
  $("logs").onclick = () => chrome.tabs.create({ url: (s.companion || "http://127.0.0.1:8765") + "/logs?source=extension" });
})();

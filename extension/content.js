// Veil content script (isolated world).
// Covers every input path (typed text, paste, file picker, drag & drop), shows a review sheet
// when detection is uncertain, and re-hydrates the reply on screen while it streams.
(() => {
  const site = veilDetectSite();
  if (!site) return;

  // Token types come from the companion's policy (so organisation-specific types like EMPID re-hydrate too).
  let TOKEN_TYPES = "PERSON|PHONE|EMAIL|ADDRESS|AADHAAR|PAN|ACCOUNT|CARD|UPI|IPADDR|CUSTID|DOB";
  const lenient = types => new RegExp(`(?<![A-Za-z0-9])(${types})(\\\\?[_\\-#]|\\s)0*(\\d{1,5})(?![0-9])`, "gi");
  let LENIENT = lenient(TOKEN_TYPES);
  const SUPPORTED = /\.(csv|tsv|xlsx|xls|xlsm|txt|md|json|docx|pdf)$/i;
  let settings = { enabled: true, alwaysReview: false };
  let healthy = false;
  let orphaned = false; // the extension was reloaded/updated while this page stayed open
  let healthTimer = 0;
  const RELOADED = "Veil was updated or reloaded. <b>Refresh this page</b> to keep using it; until then nothing is sent.";
  let bypass = false;
  const tokenMap = new Map(); // canonical token -> real value (null = unknown token)
  const tokenText = new WeakMap(); // text node -> the tokenised text the site wrote
  const pendingFiles = []; // names of files approved for this turn
  let turn = null; // the in-flight turn: {id, original, sent, t_start, counts, files}

  // ---------------------------------------------------------------- plumbing
  const invalidated = e => /context invalidated/i.test(String(e && e.message || e));
  const bg = (type, data = {}) => new Promise(res => {
    if (orphaned || !chrome.runtime?.id) return res(orphan());
    try {
      chrome.runtime.sendMessage({ type, site: site.key, ...data }, r => {
        const err = chrome.runtime.lastError?.message;
        res(err && invalidated(err) ? orphan() : r || { error: err || "no response" });
      });
    } catch (e) {
      res(invalidated(e) ? orphan() : { error: String(e) });
    }
  });
  // After an extension reload Chrome keeps this old script running but cut off from the extension.
  // Stay fail-closed (healthy = false blocks every send and upload), stop polling, and say what to do.
  function orphan() {
    if (!orphaned) {
      orphaned = true; healthy = false;
      clearInterval(healthTimer);
      try { pill(); toast(RELOADED, true, 15000); } catch { /* page not ready yet */ }
    }
    return { error: "extension reloaded: refresh the page" };
  }
  const toMain = msg => window.postMessage({ __veil: "to-main", ...msg }, location.origin);
  const canon = (type, num) => `${type.toUpperCase()}_${String(parseInt(num, 10)).padStart(3, "0")}`;
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  async function refreshHealth() {
    const r = await bg("health");
    healthy = !!r.ok;
    if (r.settings) settings = r.settings;
    const types = (r.token_types || []).filter(t => /^[A-Z][A-Z0-9]{2,15}$/.test(t)).join("|");
    if (types && types !== TOKEN_TYPES) { TOKEN_TYPES = types; LENIENT = lenient(types); }
    pill();
  }

  // ---------------------------------------------------------------- UI (closed shadow root: page JS cannot read or click it)
  let host, root;
  function ui() {
    if (root) return root;
    host = document.createElement("veil-ui");
    host.style.cssText = "all: initial; position: fixed; z-index: 2147483647; left: 12px; bottom: 12px; pointer-events: none;";
    root = host.attachShadow({ mode: "closed" });
    root.innerHTML = `<style>
      :host{all:initial} *{box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,Inter,Segoe UI,sans-serif}
      .pill{pointer-events:auto;display:flex;align-items:center;gap:6px;background:#fff;border:1px solid #e4e4e0;border-radius:999px;padding:5px 11px;font-size:12px;color:#16181d;box-shadow:0 2px 10px rgba(0,0,0,.08);cursor:default}
      .dot{width:8px;height:8px;border-radius:50%}
      .toast{position:fixed;left:12px;bottom:52px;max-width:380px;background:#16181d;color:#fff;border-radius:10px;padding:10px 12px;font-size:13px;box-shadow:0 6px 24px rgba(0,0,0,.2)}
      .toast.bad{background:#a3261d}
      .sheet{pointer-events:auto;position:fixed;inset:0;background:rgba(20,20,20,.35);display:flex;align-items:center;justify-content:center}
      .card{background:#fff;width:min(760px,94vw);max-height:86vh;overflow:auto;border-radius:14px;box-shadow:0 20px 60px rgba(0,0,0,.25);color:#16181d}
      .h{padding:16px 18px;border-bottom:1px solid #eee;display:flex;gap:10px;align-items:center}
      .h b{font-size:15px} .mark{width:20px;height:20px;border-radius:6px;background:#1f5f5b}
      .b{padding:14px 18px;font-size:13px}
      table{border-collapse:collapse;width:100%;font-size:12.5px} td,th{border-bottom:1px solid #eee;padding:5px 6px;text-align:left;vertical-align:top}
      th{color:#61646b;font-weight:600}
      .tok{background:#efe9fb;color:#5b3fa3;border-radius:4px;padding:0 3px;font-family:ui-monospace,Menlo,monospace}
      .unc{color:#9a5b00;font-weight:600}
      pre{white-space:pre-wrap;word-break:break-word;background:#fafaf8;border:1px solid #eee;border-radius:8px;padding:10px;font-size:12px;max-height:220px;overflow:auto;font-family:ui-monospace,Menlo,monospace}
      .f{padding:12px 18px;border-top:1px solid #eee;display:flex;gap:8px;justify-content:flex-end;align-items:center}
      button{font:inherit;font-weight:600;border-radius:8px;border:1px solid #ddd;background:#fff;padding:7px 14px;cursor:pointer}
      button.p{background:#1f5f5b;border-color:#1f5f5b;color:#fff}
      input[type=text]{font:inherit;padding:6px 8px;border:1px solid #ddd;border-radius:8px;width:220px}
      .muted{color:#61646b} .chips span{display:inline-block;background:#eef3f2;color:#0f3d3a;border-radius:999px;padding:2px 8px;margin:0 4px 4px 0;font-size:12px}
    </style><div class="pill" id="pill"><span class="dot" id="dot"></span><span id="pt">Veil</span></div><div id="layer"></div>`;
    (document.body || document.documentElement).appendChild(host);
    return root;
  }
  function pill() {
    const r = ui();
    const dot = r.getElementById("dot"), pt = r.getElementById("pt");
    if (!settings.enabled) { dot.style.background = "#999"; pt.textContent = "Veil off"; }
    else if (orphaned) { dot.style.background = "#a3261d"; pt.textContent = "Veil was reloaded — refresh this page (sending blocked)"; }
    else if (!healthy) { dot.style.background = "#a3261d"; pt.textContent = "Veil: companion offline — sending blocked"; }
    else { dot.style.background = "#2c8a5a"; pt.textContent = `Veil protecting ${site.label}`; }
  }
  function toast(html, bad = false, ms = 4000) {
    const r = ui();
    const t = document.createElement("div");
    t.className = "toast" + (bad ? " bad" : "");
    t.innerHTML = html;
    r.getElementById("layer").appendChild(t);
    setTimeout(() => t.remove(), ms);
  }
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const hl = s => esc(s).replace(/\b[A-Z][A-Z0-9]{2,15}_\d{3,5}\b/g, t => `<span class="tok">${t}</span>`);

  // Review sheet. Resolves {ok, allow:[values], extra:[{value,type}]}. Only trusted (real user) input counts.
  // refresh(extra) -> {preview?, files?}: re-redact with the user's added values so the sheet shows the effect.
  function review({ title, subtitle, entities = [], preview = "", files = [], unsupported = [], refresh = null }) {
    return new Promise(resolve => {
      const r = ui();
      const sheet = document.createElement("div");
      sheet.className = "sheet";
      const rows = entities.map((e, i) => `<tr><td><input type="checkbox" data-i="${i}" checked></td><td>${e.type}</td>
        <td>${esc(e.text)}</td><td>${hl(e.token)}</td><td class="${e.uncertain ? "unc" : ""}">${(e.confidence * 100).toFixed(0)}%${e.uncertain ? " · check" : ""}</td>
        <td class="muted">${esc(e.note || e.source)}</td></tr>`).join("");
      const fileBlock = f => {
        const plan = (f.report.columns || []).map(c => `<span>${esc(c.column)}: ${c.kind === "keep-scan" ? "kept" : c.kind}${c.pii_type && c.pii_type !== "TEXT" ? " " + c.pii_type : ""}</span>`).join("");
        const counts = Object.entries(f.report.entity_counts || {}).map(([k, v]) => `${k} ${v}`).join(" · ");
        const unc = (f.report.uncertain || []).length;
        return `<div style="margin-bottom:10px"><b>${esc(f.original)}</b> → <b>${esc(f.filename)}</b> <span class="muted">(${counts || "no PII found"}${unc ? `, ${unc} low-confidence items redacted` : ""})</span>
          <div class="chips" style="margin:6px 0">${plan}</div><pre>${hl(f.preview)}</pre></div>`;
      };
      const fileBlocks = `<div id="files">${files.map(fileBlock).join("")}</div>`;
      const unsup = unsupported.length ? `<p class="unc">Veil cannot inspect ${unsupported.map(esc).join(", ")} (images and other binary files may contain PII). They will be removed unless you tick: <label><input type="checkbox" id="unsup"> send them anyway</label></p>` : "";
      sheet.innerHTML = `<div class="card" role="dialog" aria-modal="true"><div class="h"><span class="mark"></span><b>${esc(title)}</b></div>
        <div class="b"><p class="muted" style="margin-top:0">${esc(subtitle || "")}</p>${unsup}${fileBlocks}
        ${entities.length ? `<table><tr><th></th><th>Type</th><th>Found (stays on your device)</th><th>Sent as</th><th>Confidence</th><th>Why</th></tr>${rows}</table>` : ""}
        ${preview ? `<p class="muted" style="margin-bottom:4px">${esc(site.label)} will receive:</p><pre id="pv">${hl(preview)}</pre>` : ""}
        <p class="muted">Missed something? <input type="text" id="add" placeholder="exact text to always redact"> <button id="addb">Redact it</button></p></div>
        <div class="f"><span class="muted" style="margin-right:auto">Unticked items are sent as-is.</span><button id="cancel">Cancel</button><button class="p" id="ok" autofocus>Send redacted</button></div></div>`;
      r.getElementById("layer").appendChild(sheet);
      const extra = [];
      const addBox = () => sheet.querySelector("#add");
      async function addValue() {
        const v = addBox().value.trim();
        if (!v || extra.some(e => e.value === v)) return;
        extra.push({ value: v, type: "PERSON" });
        addBox().value = "";
        if (!refresh) return toast(`“${esc(v)}” will be redacted.`);
        const btn = sheet.querySelector("#addb"); btn.disabled = true; btn.textContent = "Redacting…";
        const r = await refresh(extra.slice());
        btn.disabled = false; btn.textContent = "Redact it";
        if (!r) return toast(`Could not apply “${esc(v)}” — it will still be redacted when you send.`, true);
        if (r.preview != null && sheet.querySelector("#pv")) sheet.querySelector("#pv").innerHTML = hl(r.preview);
        if (r.files && sheet.querySelector("#files")) sheet.querySelector("#files").innerHTML = r.files.map(fileBlock).join("");
        toast(`“${esc(v)}” is now redacted${r.hits != null ? ` (${r.hits} found)` : ""}.`);
      }
      const finish = ok => {
        if (ok && addBox().value.trim()) extra.push({ value: addBox().value.trim(), type: "PERSON" }); // typed but not clicked
        const allow = [...sheet.querySelectorAll("input[data-i]")].filter(c => !c.checked).map(c => entities[+c.dataset.i].text);
        const sendUnsupported = !!sheet.querySelector("#unsup")?.checked;
        sheet.remove();
        resolve({ ok, allow, extra, sendUnsupported });
      };
      const trusted = fn => ev => { if (ev.isTrusted) fn(ev); };
      sheet.querySelector("#ok").addEventListener("click", trusted(() => finish(true)));
      sheet.querySelector("#cancel").addEventListener("click", trusted(() => finish(false)));
      sheet.querySelector("#addb").addEventListener("click", trusted(() => addValue()));
      sheet.addEventListener("keydown", trusted(ev => {
        if (ev.key === "Enter" && ev.target.id === "add") { ev.preventDefault(); ev.stopPropagation(); addValue(); return; }
        if (ev.key === "Enter") { ev.preventDefault(); finish(true); }
        if (ev.key === "Escape") finish(false);
      }));
      setTimeout(() => sheet.querySelector("#ok").focus(), 0);
    });
  }

  // ---------------------------------------------------------------- composer helpers
  const composer = () => document.querySelector(site.composer);
  const inComposer = el => { const c = composer(); return !!(c && el && (c === el || c.contains(el))); };
  function composerText() {
    const c = composer();
    if (!c) return "";
    return c.tagName === "TEXTAREA" ? c.value : c.innerText.replace(/\n$/, "");
  }
  function setComposerText(text) {
    const c = composer();
    if (!c) return;
    c.focus();
    if (c.tagName === "TEXTAREA") {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(c, text);
      c.dispatchEvent(new Event("input", { bubbles: true }));
    } else {
      document.execCommand("selectAll", false);
      document.execCommand("insertText", false, text);
    }
  }
  function insertAtCursor(text) {
    const c = composer();
    if (c && c.tagName === "TEXTAREA") {
      const s = c.selectionStart, e = c.selectionEnd;
      setComposerText(c.value.slice(0, s) + text + c.value.slice(e));
    } else document.execCommand("insertText", false, text);
  }

  // Redact with optional review. Returns {text, counts, entities} or null if the user cancelled / we must block.
  async function redactWithReview(text, title) {
    if (!healthy) await refreshHealth();
    if (!healthy) { toast(orphaned ? RELOADED : "Veil companion is offline, so nothing was sent. Start it with <b>make serve</b>, or turn Veil off from the toolbar.", true, 7000); return null; }
    let r = await bg("redact", { text });
    if (r.error) { toast("Veil could not redact this text, so it was not sent: " + esc(r.error), true, 7000); return null; }
    if (settings.alwaysReview || r.uncertain > 0) {
      const d = await review({ title, subtitle: r.uncertain ? `${r.uncertain} detection(s) are uncertain. Untick anything that is not personal data.` : "Review what will be sent.", entities: r.entities, preview: r.text,
        refresh: async extra => { const x = await bg("redact", { text, extra }); return x.error ? null : { preview: x.text, hits: x.entities.filter(e => e.source === "user").length }; } });
      if (!d.ok) return null;
      if (d.allow.length || d.extra.length) r = await bg("redact", { text, allow: d.allow, extra: d.extra });
    }
    return r;
  }

  // ---------------------------------------------------------------- typed text + send
  async function interceptSend(trigger) {
    const text = composerText();
    if (!text.trim()) return trigger();
    const r = await redactWithReview(text, "Review before sending");
    if (!r) return;
    if (r.text !== text) setComposerText(r.text);
    startTurn(text, r.text, r.counts);
    if (r.entities.length) toast(`Veil replaced ${r.entities.length} item(s): ${Object.entries(r.counts).map(([k, v]) => `${k}×${v}`).join(", ")}`);
    await sleep(60);
    trigger();
  }
  function clickSend() {
    const b = document.querySelector(site.sendButton);
    bypass = true;
    try { b ? b.click() : composer()?.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true })); }
    finally { bypass = false; }
  }
  document.addEventListener("keydown", ev => {
    if (bypass || !settings.enabled || ev.key !== "Enter" || ev.shiftKey || ev.isComposing || !inComposer(ev.target)) return;
    ev.preventDefault(); ev.stopImmediatePropagation();
    interceptSend(clickSend);
  }, true);
  document.addEventListener("click", ev => {
    if (bypass || !settings.enabled) return;
    const b = ev.target.closest && ev.target.closest(site.sendButton);
    if (!b) return;
    ev.preventDefault(); ev.stopImmediatePropagation();
    interceptSend(clickSend);
  }, true);

  // ---------------------------------------------------------------- paste
  document.addEventListener("paste", async ev => {
    if (bypass || !settings.enabled || !inComposer(ev.target)) return;
    const dt = ev.clipboardData;
    const files = [...(dt.files || [])];
    const text = dt.getData("text/plain");
    ev.preventDefault(); ev.stopImmediatePropagation();
    if (files.length) return deliverFiles(files, null);
    if (!text) return;
    const r = await redactWithReview(text, "Review pasted text");
    if (!r) return;
    insertAtCursor(r.text);
    if (r.entities.length) toast(`Veil redacted ${r.entities.length} item(s) in the pasted text.`);
  }, true);

  // ---------------------------------------------------------------- files: picker + drag & drop
  const fileToB64 = f => new Promise((res, rej) => { const fr = new FileReader(); fr.onload = () => res(fr.result.split(",")[1]); fr.onerror = rej; fr.readAsDataURL(f); });
  const b64ToFile = (b64, name) => { const s = atob(b64); const a = new Uint8Array(s.length); for (let i = 0; i < s.length; i++) a[i] = s.charCodeAt(i); return new File([a], name, { type: mime(name) }); };
  const mime = n => ({ csv: "text/csv", tsv: "text/tab-separated-values", txt: "text/plain", md: "text/markdown", json: "application/json",
    xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }[n.split(".").pop().toLowerCase()] || "application/octet-stream");

  async function processFiles(files) {
    if (!healthy) await refreshHealth();
    if (!healthy) { toast(orphaned ? RELOADED : "Veil companion is offline, so the file was not attached.", true, 7000); return null; }
    const out = [], reports = [], unsupported = [];
    for (const f of files) {
      if (!SUPPORTED.test(f.name)) { unsupported.push(f); continue; }
      const r = await bg("redactFile", { b64: await fileToB64(f), name: f.name });
      if (r.error) { toast(`Veil could not redact ${esc(f.name)}: ${esc(r.error)}`, true, 7000); return null; }
      reports.push({ original: f.name, ...r });
      out.push(b64ToFile(r.content_b64, r.filename));
    }
    const inspected = files.filter(f => SUPPORTED.test(f.name));
    const redo = async extra => {   // re-redact every file with the user's added values
      const reps = [], outs = [];
      for (const f of inspected) {
        const r = await bg("redactFile", { b64: await fileToB64(f), name: f.name, extra });
        if (r.error) return null;
        reps.push({ original: f.name, ...r }); outs.push(b64ToFile(r.content_b64, r.filename));
      }
      return { reps, outs };
    };
    let latest = null;
    const d = await review({ title: `Attach ${files.length} file(s) — redacted`, subtitle: "Only the redacted copy below is uploaded. The original never leaves your device.",
      files: reports, unsupported: unsupported.map(f => f.name),
      refresh: async extra => { const x = await redo(extra); latest = x && { ...x, n: extra.length }; return x && { files: x.reps }; } });
    if (!d.ok) return null;
    if (d.extra.length) {   // make sure the uploaded copies include every value the user added
      if (!latest || latest.n !== d.extra.length) latest = await redo(d.extra); // e.g. a value typed but not yet applied
      if (!latest) { toast("Veil could not apply the values you added, so nothing was attached.", true, 7000); return null; }
      out.splice(0, out.length, ...latest.outs);
    }
    if (d.sendUnsupported) out.push(...unsupported);
    const approved = out.map(f => ({ name: f.name, size: f.size }));
    pendingFiles.push(...approved.map(a => a.name));
    // Wait until the page script has recorded the approval: postMessage is async, and the site starts
    // uploading as soon as it sees the files, so handing them over first would get the upload blocked.
    if (!(await approveUploads(approved))) { toast("Veil could not prepare the upload. Please try again.", true, 7000); return null; }
    return { files: out, reports };
  }

  const approvalAcks = new Map();
  let approvalSeq = 0;
  function approveUploads(files) {
    const id = ++approvalSeq;
    return new Promise(res => {
      const t = setTimeout(() => { approvalAcks.delete(id); res(false); }, 3000);
      approvalAcks.set(id, () => { clearTimeout(t); approvalAcks.delete(id); res(true); });
      toMain({ type: "approveUploads", id, files });
    });
  }

  function setInputFiles(input, files) {
    const dt = new DataTransfer();
    files.forEach(f => dt.items.add(f));
    input.__veilBypass = true;
    input.files = dt.files;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    setTimeout(() => { input.__veilBypass = false; }, 0);
  }

  async function deliverFiles(files, input, dropTarget) {
    const res = await processFiles(files);
    if (!res || !res.files.length) { if (input) input.value = ""; return; }
    const target = input || document.querySelector(site.fileInput);
    if (target) return setInputFiles(target, res.files);
    const dt = new DataTransfer();
    res.files.forEach(f => dt.items.add(f));
    bypass = true;
    (dropTarget || composer() || document.body).dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
    bypass = false;
  }

  for (const type of ["change", "input"]) {
    document.addEventListener(type, ev => {
      const el = ev.target;
      if (!settings.enabled || !(el instanceof HTMLInputElement) || el.type !== "file" || el.__veilBypass) return;
      ev.stopImmediatePropagation();
      if (type === "input") return; // handled on change
      const files = [...(el.files || [])];
      if (files.length) deliverFiles(files, el);
    }, true);
  }
  window.addEventListener("drop", ev => {
    if (bypass || !settings.enabled || !ev.dataTransfer || !ev.dataTransfer.files || !ev.dataTransfer.files.length) return;
    ev.preventDefault(); ev.stopImmediatePropagation();
    deliverFiles([...ev.dataTransfer.files], null, ev.target);
  }, true);

  // ---------------------------------------------------------------- turns (for the side panel + session logs)
  function startTurn(original, sent, counts) {
    turn = { id: Date.now().toString(36), original, sent, counts: counts || {}, t_start: Date.now() / 1000, files: pendingFiles.splice(0), model: null, wire: null };
    bg("turn", { turn: { id: turn.id, original, sent, files: turn.files, ts: Date.now(), status: "sending" } });
  }
  function messageTokenText(el) {
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let s = "", n;
    while ((n = w.nextNode())) s += tokenText.get(n) ?? n.nodeValue;
    return s;
  }
  function finishTurn() {
    if (!turn) return;
    const msgs = document.querySelectorAll(site.assistant);
    const last = msgs[msgs.length - 1];
    if (!last) return;
    const received = messageTokenText(last).trim();
    const shown = last.innerText.trim();
    const t = turn; turn = null;
    const conv = site.conversationId();
    bg("turn", {
      turn: { id: t.id, received, shown, status: "done", wire: t.wire, model: t.model },
      log: { site: site.key, conversation_id: conv, question: t.sent, payload: t.wire || t.sent, response: received, model: t.model,
        t_start: t.t_start, t_end: Date.now() / 1000, pii_counts: t.counts, files: t.files, kind: t.files.length ? "message+files" : "message" },
    });
  }

  // ---------------------------------------------------------------- on-screen re-hydration
  const streaming = () => !!document.querySelector(site.stopButton);
  const missing = new Set();
  let fetching = false;

  // Sites render a token across several elements as often as in one text node: ChatGPT's renderer writes
  // **PERSON_035** as <strong>PERSON</strong><strong>_</strong><strong>035</strong>. So tokens are matched
  // on the joined text of a "run" (consecutive text nodes inside the same block: paragraph, cell, list item)
  // and the replacement is written back over the nodes the token spans.
  const BLOCK = "p,li,td,th,pre,h1,h2,h3,h4,h5,h6,blockquote,dt,dd,figcaption,caption,div";
  // Never write real values into an editor. ChatGPT's "Writing" blocks are ProseMirror editors: the editor
  // reads our DOM change into its document and sends it back on the next edit or follow-up. Text there keeps
  // its tokens; the network backstop and audit catch anything that still tries to leave.
  const EDITOR = '.ProseMirror, .cm-editor, [contenteditable]:not([contenteditable="false"]), textarea, input';
  function runsOf(scope) {
    const runs = [];
    let run = null, block = null;
    if (scope.closest && scope.closest(EDITOR)) return runs;
    const w = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT, {
      acceptNode: t => (t.parentElement && t.parentElement.closest(EDITOR) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
    });
    let n;
    while ((n = w.nextNode())) {
      const b = n.parentElement && n.parentElement.closest(BLOCK);
      if (!run || b !== block) { run = []; runs.push(run); block = b; }
      run.push(n);
    }
    return runs;
  }
  function rewriteRun(nodes) {
    const vals = nodes.map(n => n.nodeValue || "");
    const text = vals.join("");
    LENIENT.lastIndex = 0;
    if (!LENIENT.test(text)) return;
    const live = streaming();
    const starts = [];
    vals.reduce((o, v) => (starts.push(o), o + v.length), 0);
    const edits = nodes.map(() => []); // per node: [from, to, replacement]
    LENIENT.lastIndex = 0;
    let m;
    while ((m = LENIENT.exec(text))) {
      const [tok, type, sep, num] = m, off = m.index;
      if (/\s/.test(sep) && !(type === type.toUpperCase() || type.toLowerCase() === "person")) continue;
      if (live && off + tok.length === text.length) continue; // may still be growing ("PERSON_01" -> "PERSON_017")
      const k = canon(type, num);
      if (!tokenMap.has(k)) { missing.add(k); continue; }
      const v = tokenMap.get(k);
      if (v == null) continue;
      let first = true;
      for (let i = 0; i < nodes.length; i++) {
        const a = Math.max(off, starts[i]), b = Math.min(off + tok.length, starts[i] + vals[i].length);
        if (a >= b) continue;
        edits[i].push([a - starts[i], b - starts[i], first ? v : ""]); // the value goes where the token starts
        first = false;
      }
    }
    edits.forEach((es, i) => {
      if (!es.length) return;
      const node = nodes[i], cur = vals[i];
      let out = cur;
      for (const [a, b, r] of es.sort((x, y) => y[0] - x[0])) out = out.slice(0, a) + r + out.slice(b);
      if (out === cur) return;
      if (node.__veilOut !== cur) tokenText.set(node, cur); // keep what the site wrote (tokens) for the logs
      node.__veilOut = out;
      node.nodeValue = out;
    });
  }
  // Editors in a reply (ChatGPT's "Writing" blocks) keep their tokens. To still show real values, Veil puts a
  // read-only copy over each one and re-hydrates the copy, never the editor. Clicking the copy hands over to the
  // real editor (tokens); when focus leaves it, the copy comes back. Nothing real ever enters the editor.
  const hasToken = t => { LENIENT.lastIndex = 0; return LENIENT.test(t); };
  function mirrorEditors(scope) {
    for (const ed of scope.querySelectorAll(".ProseMirror, .cm-editor")) {
      // never the message box. (site.composer can't be used here: on ChatGPT it also matches any editable
      // ProseMirror, which is exactly what the newest writing block is.)
      if (ed.id === "prompt-textarea" || ed.closest("form, #prompt-textarea")) continue;
      const parent = ed.parentElement;
      if (!parent) continue;
      let mir = ed.__veilMirror;
      const text = ed.textContent;
      if (!hasToken(text)) {
        if (mir) { mir.remove(); ed.__veilMirror = null; parent.removeAttribute("data-veil-mirrored"); }
        continue;
      }
      // hooked before the "being edited" check: an editor the site focused on load still gets its copy on blur
      if (!ed.__veilHooked) {
        ed.__veilHooked = true;
        ed.addEventListener("focusout", () => setTimeout(() => {
          if (ed.contains(document.activeElement)) return;
          ed.__veilEditing = false;
          if (ed.__veilMirror) ed.__veilMirror.__src = null; // rebuild from what was edited
          const sc = ed.closest(site.messages);
          if (sc) scan(sc);
        }, 150));
      }
      if (ed.__veilEditing || ed.contains(document.activeElement)) continue;
      if (mir && mir.isConnected && mir.__src === text && mir.__known === tokenMap.size) continue;
      const clone = ed.cloneNode(true);
      clone.classList.remove("ProseMirror", "ProseMirror-focused", "cm-editor");
      clone.classList.add("veil-mirror");
      for (const e of [clone, ...clone.querySelectorAll("[contenteditable],[role=textbox]")]) {
        e.removeAttribute("contenteditable"); if (e.getAttribute("role") === "textbox") e.removeAttribute("role");
      }
      clone.__src = text; clone.__known = tokenMap.size;
      for (const run of runsOf(clone)) rewriteRun(run);
      clone.title = "Veil shows real values here. Click to edit: the editor itself keeps tokens.";
      clone.addEventListener("click", ev => {
        if (ev.target.closest && ev.target.closest("a")) return;
        if (!ed.isContentEditable) { ed.dispatchEvent(new MouseEvent("click", { bubbles: true })); return; }
        ed.__veilEditing = true;
        parent.removeAttribute("data-veil-mirrored");
        clone.style.display = "none";
        ed.focus();
      });
      if (mir && mir.isConnected) mir.replaceWith(clone); else ed.after(clone);
      ed.__veilMirror = clone;
      parent.setAttribute("data-veil-mirrored", "");
    }
  }
  function mirrorStyle() {
    if (document.getElementById("veil-mirror-style")) return;
    const st = document.createElement("style");
    st.id = "veil-mirror-style";
    st.textContent = "[data-veil-mirrored] > .ProseMirror, [data-veil-mirrored] > .cm-editor { display: none !important; }" +
      " .veil-mirror { cursor: text; outline: none; }";
    (document.head || document.documentElement).appendChild(st);
  }

  function scan(rootEl) {
    if (!settings.enabled) return;
    const scopes = rootEl.matches && rootEl.matches(site.messages) ? [rootEl] : [...(rootEl.querySelectorAll ? rootEl.querySelectorAll(site.messages) : [])];
    if (!scopes.length && rootEl.closest) { const m = rootEl.closest(site.messages); if (m) scopes.push(m); }
    for (const s of scopes) { for (const run of runsOf(s)) rewriteRun(run); mirrorEditors(s); }
    if (missing.size && !fetching) fetchMissing();
  }
  async function fetchMissing() {
    fetching = true;
    const want = [...missing]; missing.clear();
    const r = await bg("tokens", { tokens: want });
    fetching = false;
    if (!r || r.error || !r.map) {
      // lookup failed (companion offline, worker asleep): don't remember these as unknown, try again shortly
      want.forEach(t => missing.add(t));
      if (!orphaned) setTimeout(() => scan(document.body), 2000);
      return;
    }
    for (const t of want) tokenMap.set(t, r.map[t] ?? null);
    scan(document.body);
  }
  let queued = new Set(), raf = 0, wasStreaming = false;
  const mo = new MutationObserver(muts => {
    for (const m of muts) {
      const el = m.type === "characterData" ? m.target.parentElement : m.target;
      if (el && !(host && host.contains(el))) queued.add(el);
    }
    if (!raf) raf = requestAnimationFrame(() => {
      raf = 0;
      const els = [...queued]; queued = new Set();
      els.forEach(scan);
      const s = streaming();
      if (wasStreaming && !s) { scan(document.body); setTimeout(finishTurn, 150); }
      wasStreaming = s;
    });
  });

  // ---------------------------------------------------------------- copy + messages from the page's main world
  document.addEventListener("copy", ev => {
    // Selections in the chat are already re-hydrated on screen; make sure partial tokens are too.
    const sel = String(window.getSelection() || "");
    if (!LENIENT.test(sel)) return;
    LENIENT.lastIndex = 0;
    ev.preventDefault();
    ev.clipboardData.setData("text/plain", sel.replace(LENIENT, (m, t, s, n) => tokenMap.get(canon(t, n)) ?? m));
  }, true);

  window.addEventListener("message", async ev => {
    if (ev.source !== window || !ev.data || ev.data.__veil !== "to-content") return;
    const d = ev.data;
    if (d.type === "uploadsApproved") { const ack = approvalAcks.get(d.id); if (ack) ack(); return; }
    if (d.type === "copied") {
      // Main world saw the site write tokenised text to the clipboard. Rewrite it here (one-way:
      // real values are never handed back to page scripts).
      const r = await bg("rehydrate", { text: d.text });
      if (r && r.text && r.text !== d.text) { try { await navigator.clipboard.writeText(r.text); } catch { /* needs focus */ } }
    } else if (d.type === "redactSlots") {
      // Backstop: the site is about to send these strings. Return the redacted strings only.
      const out = [];
      let changed = 0;
      for (const s of d.texts) {
        const r = await bg("redact", { text: s });
        if (r.error) { toMain({ type: "redactSlotsResult", id: d.id, error: r.error }); return; }
        if (r.text !== s) changed += r.entities.length;
        out.push(r.text);
      }
      if (changed) toast(`Veil backstop caught ${changed} item(s) on the way out.`);
      toMain({ type: "redactSlotsResult", id: d.id, texts: out });
    } else if (d.type === "guardText") {
      // Backstop for the site's other write requests (drafts, edits, writing blocks): is a raw vault value inside?
      const r = await bg("guard", { text: d.text });
      toMain({ type: "guardTextResult", id: d.id, error: r && r.error, passed: !!(r && r.passed),
               types: ((r && r.findings) || []).map(f => f.type) });
    } else if (d.type === "wire") {
      // the exact (already tokenised) chat payload, for the "what the site received" view
      if (turn) { turn.wire = d.text; turn.model = d.model; }
      else startTurn(d.text, d.text, {});
    } else if (d.type === "blockedUpload") {
      toast(`Veil blocked an upload that it had not redacted (${esc(d.name || "unnamed")}).`, true, 7000);
    }
  });

  chrome.runtime.onMessage.addListener(msg => {
    if (msg.type === "leakAlert") toast(`Veil network audit: raw ${msg.findings.map(f => f.type).join(", ")} reached ${site.label}. Check the side panel.`, true, 10000);
    if (msg.type === "settingsChanged") { settings = { ...settings, ...msg.settings }; pill(); toMain({ type: "enabled", enabled: settings.enabled }); if (settings.enabled) scan(document.body); }
  });

  // ---------------------------------------------------------------- downloads of blob: links inside replies
  document.addEventListener("click", async ev => {
    const a = ev.target.closest && ev.target.closest("a[href]");
    if (!a || a.__veilBypass || !settings.enabled || !a.closest(site.messages)) return;
    const href = a.getAttribute("href");
    const name = a.getAttribute("download") || a.textContent.trim();
    if (!href.startsWith("blob:") || !SUPPORTED.test(name)) return;
    ev.preventDefault(); ev.stopImmediatePropagation();
    const blob = await (await fetch(href)).blob();
    const r = await bg("rehydrateFile", { b64: await fileToB64(blob), name });
    const fixed = b64ToFile(r.b64, name);
    const link = document.createElement("a");
    link.href = URL.createObjectURL(fixed); link.download = name; link.__veilBypass = true;
    document.body.appendChild(link); link.click(); link.remove();
    toast(`Downloaded ${esc(name)} with real values restored.`);
  }, true);

  // ---------------------------------------------------------------- boot
  const boot = () => {
    ui(); pill(); mirrorStyle();
    mo.observe(document.body, { childList: true, subtree: true, characterData: true });
    scan(document.body);
  };
  refreshHealth().then(() => toMain({ type: "enabled", enabled: settings.enabled }));
  if (document.body) boot(); else document.addEventListener("DOMContentLoaded", boot);
  if (!orphaned) healthTimer = setInterval(refreshHealth, 15000);
})();

// Veil main-world backstop. Runs inside the page so it can see the exact requests the site sends.
// It never holds vault values: it can only ask the content script to *redact* strings (which
// returns tokens) and report copied text one-way. Real values are never handed to page scripts.
(() => {
  const site = veilDetectSite();
  if (!site) return;
  let enabled = true;
  const approved = []; // {name, size, until} of uploads Veil produced
  const APPROVAL_MS = 15 * 60 * 1000; // sites retry slow uploads: the same redacted copy may go up more than once
  const pending = new Map();
  let seq = 0;

  const toContent = msg => window.postMessage({ __veil: "to-content", ...msg }, location.origin);
  window.addEventListener("message", ev => {
    if (ev.source !== window || !ev.data || ev.data.__veil !== "to-main") return;
    const d = ev.data;
    if (d.type === "approveUploads") {
      const until = Date.now() + APPROVAL_MS;
      approved.push(...d.files.map(f => ({ ...f, until })));
      toContent({ type: "uploadsApproved", id: d.id });
    }
    if (d.type === "enabled") enabled = d.enabled;
    if ((d.type === "redactSlotsResult" || d.type === "guardTextResult") && pending.has(d.id)) { pending.get(d.id)(d); pending.delete(d.id); }
  });
  const redactSlots = texts => new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, d => (d.error ? reject(new Error(d.error)) : resolve(d.texts)));
    toContent({ type: "redactSlots", id, texts });
    setTimeout(() => { if (pending.has(id)) { pending.delete(id); reject(new Error("Veil backstop timed out")); } }, 20000);
  });

  const guardText = text => new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, d => (d.error ? reject(new Error(d.error)) : resolve(d)));
    toContent({ type: "guardText", id, text });
    setTimeout(() => { if (pending.has(id)) { pending.delete(id); reject(new Error("Veil backstop timed out")); } }, 20000);
  });
  const WRITE = new Set(["POST", "PUT", "PATCH"]);
  const sameSite = url => { try { return new URL(url, location.href).host === location.host; } catch { return false; } };

  // Every other write request to the site (drafts, message edits, writing-block saves, feedback) is checked
  // against the vault. Clean bodies pass unchanged; a body carrying a raw value has its strings redacted,
  // and one that cannot be redacted (not JSON) is not sent.
  async function guardOther(url, method, body) {
    if (body.length < 3) return body;
    const r = await guardText(body); // throws -> not sent
    if (r.passed) return body;
    let json;
    try { json = JSON.parse(body); } catch { throw new Error(`raw ${r.types.join(", ")} in a request Veil cannot redact`); }
    const slots = [];
    (function walk(o) {
      if (Array.isArray(o)) o.forEach((v, i) => (typeof v === "string" ? v.length > 2 && slots.push([o, i]) : walk(v)));
      else if (o && typeof o === "object") for (const k of Object.keys(o)) { const v = o[k]; typeof v === "string" ? v.length > 2 && slots.push([o, k]) : walk(v); }
    })(json);
    const red = await redactSlots(slots.map(([o, k]) => o[k]));
    slots.forEach(([o, k], i) => { o[k] = red[i]; });
    const out = JSON.stringify(json);
    const again = await guardText(out);
    if (!again.passed) throw new Error(`raw ${again.types.join(", ")} still present after redaction`);
    return out;
  }

  async function guardBody(url, method, body) {
    if (!enabled || typeof body !== "string") return body;
    if (!site.isChatRequest(url, method)) return WRITE.has(method) && sameSite(url) ? guardOther(url, method, body) : body;
    let json;
    try { json = JSON.parse(body); } catch { return body; }
    const slots = site.textSlots(json);
    if (slots.length) {
      const red = await redactSlots(slots.map(([arr, i]) => arr[i])); // throws -> request is not sent
      slots.forEach(([arr, i], k) => { arr[i] = red[k]; });
    }
    const out = JSON.stringify(json);
    toContent({ type: "wire", text: slots.map(([arr, i]) => arr[i]).join("\n"), model: site.model(json) });
    return out;
  }

  // Every file in an upload must be a copy Veil produced. Bodies are either a bare File/Blob
  // (chatgpt.com PUTs) or multipart FormData (claude.ai); JSON and other bodies are not uploads.
  function uploadAllowed(body) {
    const files = body instanceof Blob ? [body]
      : body instanceof FormData ? [...body.values()].filter(v => v instanceof Blob) : [];
    const now = Date.now();
    for (let i = approved.length - 1; i >= 0; i--) if (approved[i].until < now) approved.splice(i, 1);
    for (const f of files) {
      const name = f.name;
      if (approved.some(a => (name ? a.name === name : true) && a.size === f.size)) continue;
      toContent({ type: "blockedUpload", name: name || `${f.size} bytes` });
      return false;
    }
    return true;
  }

  // ---- fetch
  const origFetch = window.fetch;
  window.fetch = async function (input, init = {}) {
    try {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      const method = ((init && init.method) || (input && input.method) || "GET").toUpperCase();
      if (enabled && site.isUpload(url, method)) {
        const body = init && init.body;
        if (body && !uploadAllowed(body)) return new Response("blocked by Veil", { status: 451 });
      }
      if (enabled && init && typeof init.body === "string") {
        init = { ...init, body: await guardBody(url, method, init.body) };
      } else if (enabled && input instanceof Request && WRITE.has(method) && (site.isChatRequest(url, method) || sameSite(url))) {
        const text = await input.clone().text();
        const body = await guardBody(url, method, text);
        input = new Request(input, { body });
      }
    } catch (e) {
      console.warn("[veil] request blocked:", e.message);
      return Promise.reject(new TypeError("Blocked by Veil: " + e.message));
    }
    return origFetch.call(this, input, init);
  };

  // ---- XMLHttpRequest
  const XO = XMLHttpRequest.prototype.open, XS = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__veil = { method: String(method).toUpperCase(), url: String(url) };
    return XO.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function (body) {
    const meta = this.__veil || {};
    if (enabled && site.isUpload(meta.url, meta.method) && body && !uploadAllowed(body)) {
      this.abort();
      return;
    }
    if (enabled && typeof body === "string" && WRITE.has(meta.method) && (site.isChatRequest(meta.url, meta.method) || sameSite(meta.url))) {
      guardBody(meta.url, meta.method, body).then(b => XS.call(this, b), () => this.abort());
      return;
    }
    return XS.call(this, body);
  };

  // ---- clipboard: the site's own "copy" button writes markdown with tokens; tell the content script
  const TOKENISH = /\b[A-Z]+_\d{3}\b/;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    const W = navigator.clipboard.writeText.bind(navigator.clipboard);
    navigator.clipboard.writeText = async text => {
      const r = await W(text);
      if (enabled && TOKENISH.test(text)) toContent({ type: "copied", text });
      return r;
    };
  }
  // claude.ai copies rich text with clipboard.write(ClipboardItem); re-hydrate its plain-text part
  if (navigator.clipboard && navigator.clipboard.write && window.ClipboardItem) {
    const CW = navigator.clipboard.write.bind(navigator.clipboard);
    navigator.clipboard.write = async items => {
      const r = await CW(items);
      try {
        for (const it of items || []) {
          if (!it.types.includes("text/plain")) continue;
          const text = await (await it.getType("text/plain")).text();
          if (enabled && TOKENISH.test(text)) toContent({ type: "copied", text });
        }
      } catch { /* clipboard formats the page made up: nothing to re-hydrate */ }
      return r;
    };
  }
})();

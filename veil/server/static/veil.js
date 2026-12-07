// Shared helpers for Veil pages. No third-party scripts are loaded anywhere in Veil.
const TOKEN_RE = /\b[A-Z][A-Z0-9]{2,15}_\d{3,5}\b/g; // any token type, incl. policy-defined ones

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function hlTokens(s, unknown = []) {
  return esc(s).replace(TOKEN_RE, t => `<span class="${unknown.includes(t) ? "unk" : "tok"}">${t}</span>`);
}

// Minimal, safe markdown (headings, bold, italics, code, lists, tables, links-as-text).
function md(src) {
  const lines = String(src || "").split("\n");
  let html = "", i = 0;
  const inline = s => esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^*])\*([^*]+)\*/g, "$1<i>$2</i>");
  while (i < lines.length) {
    const l = lines[i];
    if (/^```/.test(l)) {
      let code = []; i++;
      while (i < lines.length && !/^```/.test(lines[i])) code.push(lines[i++]);
      i++; html += `<pre><code>${esc(code.join("\n"))}</code></pre>`; continue;
    }
    if (/^\s*\|.*\|\s*$/.test(l) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      const row = r => r.trim().replace(/^\||\|$/g, "").split("|").map(c => c.trim());
      const head = row(l); i += 2;
      let body = "";
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) body += "<tr>" + row(lines[i++]).map(c => `<td>${inline(c)}</td>`).join("") + "</tr>";
      html += `<table><thead><tr>${head.map(h => `<th>${inline(h)}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table>`;
      continue;
    }
    let m;
    if ((m = l.match(/^(#{1,4})\s+(.*)/))) { html += `<h3>${inline(m[2])}</h3>`; i++; continue; }
    if (/^\s*([-*]|\d+\.)\s+/.test(l)) {
      const ordered = /^\s*\d+\./.test(l); let items = "";
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) items += `<li>${inline(lines[i++].replace(/^\s*([-*]|\d+\.)\s+/, ""))}</li>`;
      html += ordered ? `<ol>${items}</ol>` : `<ul>${items}</ul>`; continue;
    }
    if (!l.trim()) { i++; continue; }
    let para = [];
    while (i < lines.length && lines[i].trim() && !/^(#|```|\s*([-*]|\d+\.)\s|\s*\|)/.test(lines[i])) para.push(lines[i++]);
    if (!para.length) para.push(lines[i++]);
    html += `<p>${inline(para.join(" "))}</p>`;
  }
  return html;
}

function fmtMs(ms) { return ms == null ? "–" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`; }
function fmtCost(c) { return c == null ? "–" : `$${c.toFixed(c < 0.01 ? 4 : 3)}`; }
function fmtTime(ts) { const d = new Date(ts); return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" }); }
async function api(path, opts = {}) {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error((await r.text()).slice(0, 400));
  return r.json();
}
function topbar(active, extra = "") {
  return `<div class="topbar"><a class="brand" href="/"><span class="mark"></span>Veil</a>
    <nav><a href="/demo" class="${active === "demo" ? "on" : ""}">SDK demo</a><a href="/logs" class="${active === "logs" ? "on" : ""}">Session logs</a>
    <a href="/#install">Install</a></nav><div class="spacer"></div>${extra}</div>`;
}

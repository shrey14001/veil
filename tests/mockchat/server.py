"""MockChat: a local stand-in for ChatGPT used to test the extension end to end.

It copies the parts of ChatGPT the extension depends on (contenteditable #prompt-textarea,
send/stop buttons, data-message-author-role messages, file upload via /backend-api/files +
PUT, a streamed /backend-api/conversation reply, a copy button, a blob: download) and it
RECORDS EVERY BYTE IT RECEIVES, so tests can assert that no raw PII ever arrived.

Run: python tests/mockchat/server.py  (http://localhost:8790)
"""
import asyncio
import json
import re
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

app = FastAPI()
RECEIVED: list[dict] = []
UPLOADS: dict[str, bytes] = {}
TOK = re.compile(r"\b(?:PERSON|PHONE|EMAIL|ADDRESS|AADHAAR|PAN|ACCOUNT|CARD|UPI|CUSTID)_\d{3}\b")


@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE


@app.post("/backend-api/files")
async def create_file(req: Request):
    body = await req.body()
    RECEIVED.append({"kind": "file-meta", "body": body.decode(errors="replace")})
    fid = "file-" + uuid.uuid4().hex[:8]
    return {"file_id": fid, "upload_url": f"/upload/{fid}"}


@app.put("/upload/{fid}")
async def upload(fid: str, req: Request):
    data = await req.body()
    UPLOADS[fid] = data
    RECEIVED.append({"kind": "upload", "file_id": fid, "body": data.decode(errors="replace")})
    return {"ok": True}


@app.post("/backend-api/conversation")
async def conversation(req: Request):
    raw = await req.body()
    RECEIVED.append({"kind": "conversation", "body": raw.decode(errors="replace")})
    body = json.loads(raw)
    text = " ".join(p for m in body.get("messages", []) for p in m["content"]["parts"])
    for fid in body.get("attachments", []):
        text += "\n" + UPLOADS.get(fid, b"").decode(errors="replace")
    toks = list(dict.fromkeys(TOK.findall(text)))
    people = [t for t in toks if t.startswith("PERSON")]
    phones = [t for t in toks if t.startswith(("PHONE", "EMAIL"))]
    if people:
        p2 = people[1] if len(people) > 1 else people[0]
        reply = (f"Here is what I found. The top customer is **{people[0]}** (contact {phones[0] if phones else 'n/a'}). "
                 f"Also follow up with Person {int(p2.split('_')[1])} and {people[-1].replace('_', '-')}. "
                 f"I could not find PERSON_999 in your data. Full list: {', '.join(toks[:12])}.")
    else:
        reply = f"Got it — {len(text)} characters, no identifiers to discuss."

    async def stream():
        i = 0
        sizes = [3, 5, 2, 7, 4]
        k = 0
        while i < len(reply):
            n = sizes[k % len(sizes)]
            yield f"data: {json.dumps({'t': reply[i:i + n]})}\n\n"
            i += n
            k += 1
            await asyncio.sleep(0.02)
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/backend-api/drafts")
async def drafts(req: Request):
    RECEIVED.append({"kind": "draft", "body": (await req.body()).decode(errors="replace")})
    return {"ok": True}


@app.get("/mock/received")
def received():
    return JSONResponse(RECEIVED)


@app.post("/mock/reset")
def reset():
    RECEIVED.clear()
    UPLOADS.clear()
    return {"ok": True}


PAGE = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>MockChat</title>
<style>body{font:14px system-ui;margin:0;display:flex;flex-direction:column;height:100vh}
#log{flex:1;overflow:auto;padding:16px}[data-message-author-role]{margin:8px 0;padding:10px;border-radius:8px;max-width:760px}
[data-message-author-role=user]{background:#eef;margin-left:auto}[data-message-author-role=assistant]{background:#f5f5f5}
#bar{display:flex;gap:8px;padding:12px;border-top:1px solid #ddd;align-items:flex-end}
#prompt-textarea{flex:1;min-height:40px;border:1px solid #ccc;border-radius:8px;padding:8px;white-space:pre-wrap}
#chips{font-size:12px;color:#555}</style></head><body>
<div id="log"></div>
<div id="chips"></div>
<div id="bar"><input type="file" id="file" multiple><div id="prompt-textarea" contenteditable="true"></div>
<button data-testid="send-button" id="send">Send</button></div>
<script>
let attached = [];
const log = document.getElementById("log"), ed = document.getElementById("prompt-textarea");
document.getElementById("file").addEventListener("change", e => {
  // ?eager=1 behaves like chatgpt.com: the upload starts the moment files are picked, not on send
  if (new URLSearchParams(location.search).has("eager"))
    window.__eager = Promise.all([...e.target.files].map(f => fetch("/upload/eager-" + Math.random().toString(36).slice(2), {method:"PUT", body: f}).then(r => r.status, () => 0)));
  attached.push(...e.target.files); chips(); });
document.body.addEventListener("dragover", e => e.preventDefault());
document.body.addEventListener("drop", e => { e.preventDefault(); attached.push(...e.dataTransfer.files); chips(); });
function chips(){ document.getElementById("chips").textContent = attached.map(f => "📎 " + f.name).join("  "); }
ed.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } });
document.getElementById("send").addEventListener("click", send);
async function send() {
  const text = ed.innerText.trim();
  if (!text && !attached.length) return;
  const u = document.createElement("div"); u.dataset.messageAuthorRole = "user"; u.textContent = text + (attached.length ? "  [" + attached.map(f=>f.name).join(", ") + "]" : ""); log.appendChild(u);
  ed.innerHTML = "";
  const ids = [];
  for (const f of attached) {
    const meta = await (await fetch("/backend-api/files", {method:"POST", headers:{"content-type":"application/json"}, body: JSON.stringify({name:f.name, size:f.size})})).json();
    await fetch(meta.upload_url, {method:"PUT", body: f});
    ids.push(meta.file_id);
  }
  attached = []; chips();
  const a = document.createElement("div"); a.dataset.messageAuthorRole = "assistant"; const md = document.createElement("div"); md.className = "markdown"; a.appendChild(md); log.appendChild(a);
  const stop = document.createElement("button"); stop.dataset.testid = "stop-button"; stop.textContent = "Stop"; document.getElementById("bar").appendChild(stop);
  const r = await fetch("/backend-api/conversation", {method:"POST", headers:{"content-type":"application/json"},
    body: JSON.stringify({action:"next", model:"gpt-mock", messages:[{author:{role:"user"}, content:{content_type:"text", parts:[text]}}], attachments: ids})});
  const reader = r.body.getReader(); const dec = new TextDecoder(); let full = "", buf = "";
  while (true) {
    const {value, done} = await reader.read(); if (done) break;
    buf += dec.decode(value, {stream:true});
    let i; while ((i = buf.indexOf("\n\n")) >= 0) { const ev = buf.slice(0, i); buf = buf.slice(i + 2);
      const d = ev.replace(/^data: /, ""); if (d === "[DONE]") continue; full += JSON.parse(d).t; md.textContent = full; }
  }
  // Like ChatGPT's renderer (Dec 2026): once streamed, the reply is re-rendered as markdown, and bold text is
  // written piece by piece, so **PERSON_001** becomes <strong>PERSON</strong><strong>_</strong><strong>001</strong>.
  // Tables do the same in their cells.
  const esc = x => x.replace(/[&<>]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;"}[c]));
  const pieces = x => x.split(/(_)/).filter(Boolean).map(p => "<strong>" + esc(p) + "</strong>").join("");
  const para = l => l.split(/(\*\*[^*]+\*\*)/).map(g => /^\*\*.*\*\*$/.test(g) ? pieces(g.slice(2, -2)) : esc(g)).join("");
  const first = (full.match(/\bPERSON_\d{3}\b/) || [])[0];
  md.innerHTML = full.split("\n").map(l => "<p>" + para(l) + "</p>").join("")
    + (first ? "<table><tr><th>Rank</th><th>Customer Name</th></tr><tr><td>1</td><td>" + pieces(first) + "</td></tr></table>" : "");
  stop.remove();
  const tools = document.createElement("div");
  const copy = document.createElement("button"); copy.dataset.testid = "copy-turn-action-button"; copy.textContent = "Copy";
  copy.onclick = () => navigator.clipboard.writeText(full);
  const csv = "customer,contact\n" + (full.match(/PERSON_\d{3}/g)||[]).map(p => p + ",see notes").join("\n");
  const dl = document.createElement("a"); dl.href = URL.createObjectURL(new Blob([csv], {type:"text/csv"})); dl.download = "analysis.csv"; dl.textContent = "analysis.csv";
  tools.append(copy, " ", dl); a.appendChild(tools);
}
</script></body></html>"""

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8790, log_level="warning")

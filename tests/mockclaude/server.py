"""MockClaude: a local stand-in for claude.ai used to test the extension end to end.

It copies the parts of claude.ai the extension depends on (as seen on the live site, Dec 2026):
a contenteditable [data-testid=chat-input], [data-testid=chat-input-send], a hidden
input[data-testid=file-upload], [data-testid=user-message] / [data-testid=assistant-message]
with data-is-streaming, and [data-testid=action-bar-copy] that copies with clipboard.write().

Request shapes follow claude.ai too:
* text files are read in the browser and sent inline as attachments[].extracted_content,
* other files are uploaded straight away as multipart FormData (POST /api/{org}/upload),
* the message is a JSON POST to /api/organizations/{org}/chat_conversations/{id}/completion
  with a `prompt`, and the reply streams back as server-sent events.

Like MockChat it RECORDS EVERY BYTE IT RECEIVES, so tests can assert that no raw PII arrived.

Run: python tests/mockclaude/server.py  (http://localhost:8791)
"""
import asyncio
import io
import json
import re
import uuid

from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

app = FastAPI()
RECEIVED: list[dict] = []
UPLOADS: dict[str, str] = {}
TOK = re.compile(r"\b(?:PERSON|PHONE|EMAIL|ADDRESS|AADHAAR|PAN|ACCOUNT|CARD|UPI|CUSTID)_\d{3}\b")


def _as_text(name: str, data: bytes) -> str:
    if name.lower().endswith((".xlsx", ".xlsm")):
        import pandas as pd

        return pd.read_excel(io.BytesIO(data)).to_csv(index=False)
    return data.decode(errors="replace")


@app.get("/", response_class=HTMLResponse)
def page():
    return PAGE


@app.post("/api/{org}/upload")
async def upload(org: str, file: UploadFile = File(...)):
    data = await file.read()
    fid = str(uuid.uuid4())
    UPLOADS[fid] = _as_text(file.filename or "", data)
    RECEIVED.append({"kind": "upload", "name": file.filename, "body": UPLOADS[fid]})
    return {"file_uuid": fid, "file_name": file.filename}


@app.post("/api/organizations/{org}/chat_conversations/{conv}/completion")
async def completion(org: str, conv: str, req: Request):
    raw = await req.body()
    RECEIVED.append({"kind": "completion", "body": raw.decode(errors="replace")})
    body = json.loads(raw)
    text = body.get("prompt", "")
    for a in body.get("attachments", []):
        text += "\n" + a.get("extracted_content", "")
    for fid in body.get("files", []):
        text += "\n" + UPLOADS.get(fid, "")
    toks = list(dict.fromkeys(TOK.findall(text)))
    people = [t for t in toks if t.startswith("PERSON")]
    phones = [t for t in toks if t.startswith(("PHONE", "EMAIL"))]
    if people:
        p2 = people[1] if len(people) > 1 else people[0]
        reply = (f"Here is what I found. The top customer is **{people[0]}** (contact {phones[0] if phones else 'n/a'}). "
                 f"Also follow up with Person {int(p2.split('_')[1])} and {people[-1].replace('_', '-')}. "
                 f"I could not find PERSON_999 in your data. Full list: {', '.join(toks[:12])}.")
    else:
        reply = f"Got it: {len(text)} characters, no identifiers to discuss."

    async def stream():
        sizes, i, k = [4, 2, 6, 3, 5], 0, 0
        while i < len(reply):
            n = sizes[k % len(sizes)]
            yield f"event: completion\ndata: {json.dumps({'type': 'completion', 'completion': reply[i:i + n]})}\n\n"
            i, k = i + n, k + 1
            await asyncio.sleep(0.02)
        yield f"event: message_stop\ndata: {json.dumps({'type': 'message_stop'})}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/mock/received")
def received():
    return JSONResponse(RECEIVED)


@app.post("/mock/reset")
def reset():
    RECEIVED.clear()
    UPLOADS.clear()
    return {"ok": True}


PAGE = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>MockClaude</title>
<style>body{font:14px system-ui;margin:0;display:flex;flex-direction:column;height:100vh;background:#faf9f5}
#log{flex:1;overflow:auto;padding:16px}[data-testid=user-message],[data-testid=assistant-message]{margin:8px 0;padding:10px;border-radius:8px;max-width:760px}
[data-testid=user-message]{background:#eee;margin-left:auto}
fieldset{display:flex;gap:8px;padding:12px;border:0;border-top:1px solid #ddd;align-items:flex-end;margin:0}
[data-testid=chat-input]{flex:1;min-height:40px;border:1px solid #ccc;border-radius:8px;padding:8px;white-space:pre-wrap;background:#fff}
#chips{font-size:12px;color:#555;padding:0 12px}</style></head><body>
<div id="log" data-testid="transcript-list" role="feed"></div>
<div id="chips"></div>
<fieldset>
<input type="file" id="file" data-testid="file-upload" aria-label="Upload files" multiple hidden>
<button type="button" data-testid="chat-input-attach" onclick="document.getElementById('file').click()">+</button>
<div id="box" contenteditable="true" role="textbox" data-testid="chat-input" aria-label="Write your prompt to Claude"></div>
<button type="submit" data-testid="chat-input-send" aria-label="Send message" id="send">Send</button>
</fieldset>
<script>
let attachments = [], files = [], names = [];
window.__uploads = [];
const log = document.getElementById("log"), box = document.getElementById("box");
const INLINE = /\.(csv|tsv|txt|md|json)$/i;
function chips(){ document.getElementById("chips").textContent = names.map(n => "📎 " + n).join("  "); }
document.getElementById("file").addEventListener("change", async e => {
  for (const f of [...e.target.files]) {
    names.push(f.name); chips();
    if (INLINE.test(f.name)) {   // like claude.ai: text files are read here and sent inline
      attachments.push({file_name: f.name, file_size: f.size, file_type: f.type, extracted_content: await f.text()});
      window.__uploads.push("inline");
    } else {                     // other files upload at once, as multipart form data
      const fd = new FormData(); fd.append("file", f);
      const r = await fetch("/api/org-1/upload", {method: "POST", body: fd}).catch(() => ({status: 0}));
      window.__uploads.push(r.status);
      if (r.status === 200) files.push((await r.json()).file_uuid);
    }
  }
});
box.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } });
document.getElementById("send").addEventListener("click", send);
async function send() {
  const text = box.innerText.trim();
  if (!text && !attachments.length && !files.length) return;
  const u = document.createElement("div"); u.dataset.testid = "user-message"; u.textContent = text + (names.length ? "  [" + names.join(", ") + "]" : ""); log.appendChild(u);
  box.innerHTML = "";
  const body = {prompt: text, model: "claude-mock", timezone: "Asia/Kolkata", rendering_mode: "messages", attachments, files};
  attachments = []; files = []; names = []; chips();
  const a = document.createElement("div"); a.dataset.testid = "assistant-message"; a.dataset.isStreaming = "true";
  const md = document.createElement("div"); md.className = "font-claude-response"; a.appendChild(md); log.appendChild(a);
  const r = await fetch("/api/organizations/org-1/chat_conversations/conv-1/completion", {method: "POST",
    headers: {"content-type": "application/json"}, body: JSON.stringify(body)});
  const reader = r.body.getReader(); const dec = new TextDecoder(); let full = "", buf = "";
  while (true) {
    const {value, done} = await reader.read(); if (done) break;
    buf += dec.decode(value, {stream: true});
    let i; while ((i = buf.indexOf("\n\n")) >= 0) { const ev = buf.slice(0, i); buf = buf.slice(i + 2);
      const line = ev.split("\n").find(l => l.startsWith("data: ")); if (!line) continue;
      const d = JSON.parse(line.slice(6)); if (d.type === "completion") { full += d.completion; md.textContent = full; } }
  }
  a.dataset.isStreaming = "false";
  const copy = document.createElement("button"); copy.dataset.testid = "action-bar-copy"; copy.setAttribute("aria-label", "Copy"); copy.textContent = "Copy";
  copy.onclick = () => navigator.clipboard.write([new ClipboardItem({"text/plain": new Blob([full], {type: "text/plain"})})]);
  a.appendChild(copy);
}
</script></body></html>"""

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8791, log_level="warning")

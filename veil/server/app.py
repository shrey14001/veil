"""Veil local service (127.0.0.1:8765).

One process, three jobs, all inside the trusted boundary (the user's machine):
  /v1/*        companion API for the Chrome extension (redact, rehydrate, guard, log)
  /api/demo/*  the SDK three-view demo (upload -> what the agent saw -> what you get)
  /api/logs/*  session-log search + replay (OpenSearch, or SQLite fallback)

Security: binds to loopback only; rejects any browser Origin that is not this app or a
chrome-extension://; rejects non-loopback Host headers (DNS-rebinding defence).
"""
from __future__ import annotations

import base64
import json
import os
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import __version__
from ..audit import StoreSink, build_event
from ..files import kind_of
from ..logstore import get_store
from ..entities import TOKEN_TYPES
from ..names import ner_available
from ..policy import get_policy
from ..rehydrate import tokens_in
from ..session import Session
from ..vault import VEIL_HOME, Vault

STATIC = Path(__file__).with_name("static")
ROOT = Path(__file__).resolve().parents[2]
ALLOWED_EXT_ID = os.environ.get("VEIL_EXTENSION_ID")  # optionally pin one extension id

app = FastAPI(title="Veil", version=__version__)
store = get_store()
sink = StoreSink(store)

_ext_sessions: dict[str, Session] = {}
_demos: dict[str, dict] = {}


@app.middleware("http")
async def boundary(request: Request, call_next):
    host = (request.headers.get("host") or "").split(":")[0]
    if host not in ("127.0.0.1", "localhost", "testserver"):
        return JSONResponse({"error": "forbidden host"}, status_code=403)
    origin = request.headers.get("origin")
    ok_origin = (
        origin is None
        or origin.startswith(("http://127.0.0.1:", "http://localhost:"))
        or (origin.startswith("chrome-extension://") and (not ALLOWED_EXT_ID or origin.endswith(ALLOWED_EXT_ID)))
    )
    if not ok_origin:
        return JSONResponse({"error": "origin not allowed"}, status_code=403)
    if request.method == "OPTIONS":
        resp = Response(status_code=204)
    else:
        resp = await call_next(request)
    if origin and ok_origin:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Headers"] = "content-type"
        resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
    return resp


def ext_session(site: str) -> Session:
    site = (site or "unknown").lower()
    if site not in _ext_sessions:
        _ext_sessions[site] = Session(user=os.environ.get("USER", "local"), source="extension", site=site,
                                      namespace=f"ext:{site}", sink=sink, session_id=f"ext-{site}")
    return _ext_sessions[site]


# ============================================================================ companion API
class RedactReq(BaseModel):
    text: str
    site: str = "chatgpt"
    use_ner: bool = True
    extra_values: list[dict] = []
    allow_values: list[str] = []


@app.get("/v1/health")
def health():
    pol = get_policy()
    return {"ok": True, "version": __version__, "ner": ner_available(), "log_backend": store.name,
            "policy": pol.name, "token_types": list(TOKEN_TYPES), "review_threshold": pol.review_threshold}


@app.get("/v1/policy")
def policy_info():
    """The active redaction policy (no values, only rules): what is detected and what happens to it."""
    return get_policy().describe()


@app.post("/v1/redact")
def redact(req: RedactReq):
    s = ext_session(req.site)
    for v in req.allow_values:
        s.redactor.allow(v)
    for ev in req.extra_values:
        s.redactor.add_user_value(ev["value"], ev.get("type", "PERSON"))
    res = s.redactor.redact_text(req.text, use_ner=req.use_ner)
    return {
        "text": res.text,
        "entities": [e.public(include_value=True) for e in res.entities],  # raw values stay on this machine
        "counts": res.counts(),
        "uncertain": len(res.uncertain),
    }


@app.post("/v1/redact-file")
async def redact_file(file: UploadFile = File(...), site: str = Form("chatgpt"), extra: str = Form("[]")):
    s = ext_session(site)
    for ev in json.loads(extra or "[]"):  # "Missed something?" values from the review sheet
        if str(ev.get("value", "")).strip():
            s.redactor.add_user_value(str(ev["value"]).strip(), ev.get("type", "PERSON"))
    data = await file.read()
    if kind_of(file.filename) == "unsupported":
        raise HTTPException(415, f"Veil cannot inspect {file.filename}")
    out, name, report = s.redact_file(data, file.filename)
    preview = ""
    if name.endswith((".csv", ".txt", ".tsv")):
        preview = "\n".join(out.decode(errors="replace").splitlines()[:12])
    else:
        import io

        import pandas as pd

        preview = pd.read_excel(io.BytesIO(out)).head(10).to_csv(index=False)
    return {"filename": name, "content_b64": base64.b64encode(out).decode(), "report": report,
            "preview": preview, "bytes": len(out)}


class TextReq(BaseModel):
    text: str
    site: str = "chatgpt"


@app.post("/v1/rehydrate")
def rehydrate(req: TextReq):
    r = ext_session(req.site).rehydrate_text(req.text)
    return {"text": r.text, "replaced": r.replaced, "unknown_tokens": r.unknown_tokens}


@app.post("/v1/rehydrate-file")
async def rehydrate_file(file: UploadFile = File(...), site: str = Form("chatgpt")):
    s = ext_session(site)
    data = await file.read()
    out = s.rehydrator.file_bytes(data, file.filename)
    return Response(out, media_type="application/octet-stream",
                    headers={"content-disposition": f'attachment; filename="{file.filename}"'})


class TokensReq(BaseModel):
    tokens: list[str]
    site: str = "chatgpt"


@app.post("/v1/tokens")
def token_values(req: TokensReq):
    s = ext_session(req.site)
    return {"map": {t: v for t in req.tokens[:2000] if (v := s.vault.value(t)) is not None}}


class GuardReq(BaseModel):
    site: str = "chatgpt"
    text: str | None = None
    b64: str | None = None
    url: str | None = None


@app.post("/v1/guard")
def guard(req: GuardReq):
    s = ext_session(req.site)
    text = req.text or ""
    if req.b64:
        text += base64.b64decode(req.b64).decode("utf-8", errors="ignore")
    findings = s.guard.scan(text)
    return {"passed": not findings, "findings": [{"type": f["type"], "token": f["token"]} for f in findings],
            "bytes": len(text.encode())}


class ExtLog(BaseModel):
    site: str
    conversation_id: str | None = None
    question: str | None = None  # tokenised
    payload: str  # tokenised text that was sent
    response: str = ""  # tokenised assistant reply
    model: str | None = None
    t_start: float
    t_end: float
    pii_counts: dict = {}
    files: list[str] = []
    kind: str = "message"
    turn: int | None = None


@app.post("/v1/ext/log")
def ext_log(ev: ExtLog):
    s = ext_session(ev.site)
    findings = s.guard.scan(ev.payload + "\n" + ev.response + "\n" + (ev.question or ""))
    sid = f"{ev.site}:{ev.conversation_id or 'new'}"
    doc = build_event(
        session_id=sid, turn=ev.turn or 0, user=s.user, source="extension", site=ev.site, model=ev.model,
        question=ev.question, payload=ev.payload, response=ev.response, pii_counts=ev.pii_counts,
        t_start=ev.t_start, t_end=ev.t_end, guard={"passed": not findings, "bytes": len(ev.payload.encode())},
        status="ok" if not findings else "leak_detected",
        extra={"vault_ns": f"ext:{ev.site}", "files": ev.files, "kind": ev.kind},
    )
    if findings:  # never store raw values, even in an incident record
        doc["payload"] = doc["response"] = "[withheld: raw PII detected by guard]"
        doc["error"] = json.dumps([{"type": f["type"], "token": f["token"]} for f in findings])
    store.index(doc)
    return {"ok": True, "event_id": doc["event_id"], "guard_passed": not findings}


# ============================================================================ log search API
@app.post("/v1/logs")
async def ingest(request: Request):
    doc = await request.json()
    docs = doc if isinstance(doc, list) else [doc]
    n = store.bulk(docs)
    return {"indexed": n}


@app.get("/api/logs/search")
def search_logs(q: str | None = None, source: str | None = None, site: str | None = None,
                pii_type: str | None = None, token: str | None = None, last: str | None = None,
                ts_from: str | None = None, ts_to: str | None = None, sessions: bool = False,
                size: int = 50, offset: int = 0):
    store.refresh() if hasattr(store, "refresh") and store.name == "opensearch" else None
    return store.search(q=q or None, source=source or None, site=site or None, pii_type=pii_type or None,
                        token=token or None, last=last or None, ts_from=ts_from or None, ts_to=ts_to or None,
                        group_sessions=sessions, size=min(size, 200), from_=offset)


@app.get("/api/logs/session/{session_id}")
def get_session(session_id: str):
    t = time.perf_counter()
    ev = store.session(session_id)
    return {"session_id": session_id, "events": ev, "took_ms": round((time.perf_counter() - t) * 1000, 2)}


@app.get("/api/logs/stats")
def log_stats():
    return {"backend": store.name, **store.stats()}


class RevealReq(BaseModel):
    vault_ns: str
    texts: list[str]


@app.post("/api/logs/reveal")
def reveal(req: RevealReq):
    """Local-only: re-hydrate logged (tokenised) text with the vault namespace that produced it."""
    from ..rehydrate import Rehydrator

    v = Vault(namespace=req.vault_ns)
    r = Rehydrator(v.value)
    out = [r(t) for t in req.texts]
    v.close()
    return {"texts": out}


# ============================================================================ SDK demo API
def _preview(df, n=200):
    d = df.head(n).astype(object).where(df.head(n).notna(), None)
    return {"columns": [str(c) for c in d.columns], "rows": d.values.tolist(), "total_rows": int(len(df))}


@app.get("/api/config")
def config():
    from ..adapters.http_chat import GEMINI_DEFAULT_MODEL
    from ..agent.analyst import resolve_provider

    provider = resolve_provider()
    model = (os.environ.get("VEIL_GEMINI_MODEL", GEMINI_DEFAULT_MODEL) if provider == "gemini"
             else os.environ.get("VEIL_MODEL", "claude-opus-5-5"))
    return {"has_api_key": provider is not None, "provider": provider or "simulated",
            "model": model, "version": __version__,
            "log_backend": store.name, "ner": ner_available(), "policy": get_policy().name,
            "token_types": list(TOKEN_TYPES)}


def _new_demo(data: bytes, filename: str, mode: str) -> dict:
    from ..agent import Analyst, ChatAnalyst

    demo_id = uuid.uuid4().hex[:12]
    s = Session(user=os.environ.get("USER", "local"), source="sdk", site="veil-demo", sink=sink,
                session_id=f"demo-{demo_id}")
    client = None
    if mode == "simulated" or not config()["has_api_key"]:
        from ..testing import ScriptedClaude

        client, mode = ScriptedClaude(), "simulated"
    out = VEIL_HOME / "demo" / demo_id
    cls = ChatAnalyst if client is None and config()["provider"] == "gemini" else Analyst
    a = cls(session=s, client=client, out_dir=out)
    if client is None:
        mode = config()["provider"]
    report = a.load(data, filename)
    _demos[demo_id] = {"analyst": a, "mode": mode}
    return {"demo_id": demo_id, "mode": mode, "filename": filename, "original": _preview(a.df),
            "tokenised": _preview(a.df_tok), "report": report, "vault_entries": len(s.vault)}


@app.post("/api/demo/upload")
async def demo_upload(file: UploadFile = File(...), mode: str = Form("auto")):
    return _new_demo(await file.read(), file.filename, mode)


@app.post("/api/demo/sample")
def demo_sample(mode: str = Form("auto")):
    p = ROOT / "data" / "customers.xlsx"
    return _new_demo(p.read_bytes(), p.name, mode)


class AskReq(BaseModel):
    demo_id: str
    question: str


@app.post("/api/demo/ask")
def demo_ask(req: AskReq):
    d = _demos.get(req.demo_id)
    if not d:
        raise HTTPException(404, "unknown demo session; upload again")
    a = d["analyst"]
    try:
        r = a.ask(req.question)
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}")
    res = r.to_dict()
    for c in res["charts"]:
        c["user_url"] = f"/api/demo/{req.demo_id}/file/user/{c['name']}"
        c["agent_url"] = f"/api/demo/{req.demo_id}/file/agent/{c['name']}"
    for f in res["files"]:
        f["user_url"] = f"/api/demo/{req.demo_id}/file/user/{f['name']}"
        f["agent_url"] = f"/api/demo/{req.demo_id}/file/agent/{f['name']}"
    res["mode"] = d["mode"]
    res["session_id"] = a.session.session_id
    res["guard"] = {"payloads_checked": len(res["payloads"]), "values_in_vault": len(a.session.vault)}
    return res


@app.get("/api/demo/{demo_id}/file/{side}/{name}")
def demo_file(demo_id: str, side: str, name: str):
    d = _demos.get(demo_id)
    if not d or side not in ("user", "agent") or "/" in name or ".." in name:
        raise HTTPException(404)
    p = d["analyst"].out / side / name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


# ============================================================================ pages
@app.get("/", response_class=HTMLResponse)
def landing():
    return (STATIC / "index.html").read_text()


@app.get("/demo", response_class=HTMLResponse)
def demo_page():
    return (STATIC / "demo.html").read_text()


@app.get("/logs", response_class=HTMLResponse)
def logs_page():
    return (STATIC / "logs.html").read_text()


app.mount("/static", StaticFiles(directory=STATIC), name="static")


def main(host: str = "127.0.0.1", port: int = 8765):
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="warning")

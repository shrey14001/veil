"""Drop-in wrapper for the Anthropic Python SDK.

    from anthropic import Anthropic
    import veil
    session = veil.Session()
    client = veil.wrap_anthropic(Anthropic(), session, token_space_tools={"run_python"})
    resp = client.messages.create(model="claude-opus-5-5", max_tokens=4000, messages=[...])

What it does on every call
  * redacts system prompt, every text block, tool_use inputs and tool_result contents
  * runs the egress guard on the exact request (raises veil.LeakError on raw PII)
  * calls the real client
  * returns a copy of the response whose text and tool inputs are re-hydrated
  * logs the tokenised request/response, usage, latency and cost

Tool calls: by default tool_use inputs are re-hydrated so your local tools receive
real values (e.g. send_email gets the real address). Tools that operate on the
tokenised data itself (e.g. a pandas sandbox) are listed in `token_space_tools`
and keep tokens.

History fidelity: when you append a returned (re-hydrated) block to `messages`,
the wrapper swaps the exact original tokenised block back in, so the model sees
byte-identical history (important for signed thinking blocks / preserved thinking).
"""
from __future__ import annotations

import copy
import json
import time

from ..entities import LeakError
from ..session import Session


def _dump(block) -> dict:
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    return dict(block)


def _key(d: dict) -> str:
    return json.dumps(d, sort_keys=True, ensure_ascii=False, default=str)


class VeilAnthropic:
    def __init__(self, client, session: Session, token_space_tools=()):
        self._client = client
        self.session = session
        self.token_space_tools = set(token_space_tools)
        self._originals: dict[str, dict] = {}
        self.last_request: dict | None = None
        self.last_unknown_tokens: list[str] = []
        self.messages = _Messages(self)

    # ------------------------------------------------------------- request side
    def _redact_block(self, b: dict, role: str) -> dict:
        t = b.get("type")
        if role == "assistant":
            orig = self._originals.get(_key(b))
            if orig is not None:
                return copy.deepcopy(orig)
        if t == "text":
            return {**b, "text": self.session.redact_text(b["text"]).text}
        if t == "tool_use":
            return {**b, "input": self.session.redact(b.get("input", {}))}
        if t == "tool_result":
            c = b.get("content")
            if isinstance(c, str):
                return {**b, "content": self.session.redact_text(c).text}
            if isinstance(c, list):
                return {**b, "content": [self._redact_block(_dump(x), "user") for x in c]}
            return b
        if t == "document" and b.get("source", {}).get("type") == "text":
            src = dict(b["source"])
            src["data"] = self.session.redact_text(src["data"]).text
            return {**b, "source": src}
        return b  # thinking / redacted_thinking / image / server tool blocks pass through untouched

    def redact_request(self, kw: dict) -> dict:
        req = dict(kw)
        sys_ = req.get("system")
        if isinstance(sys_, str):
            req["system"] = self.session.redact_text(sys_, use_ner=False).text
        elif isinstance(sys_, list):
            req["system"] = [self._redact_block(_dump(b), "system") for b in sys_]
        msgs = []
        for m in req.get("messages", []):
            role = m["role"]
            c = m["content"]
            if isinstance(c, str):
                msgs.append({"role": role, "content": self.session.redact_text(c).text})
            else:
                msgs.append({"role": role, "content": [self._redact_block(_dump(b), role) for b in c]})
        req["messages"] = msgs
        return req

    # ------------------------------------------------------------- response side
    def rehydrate_response(self, resp):
        new_blocks = []
        unknown: list[str] = []
        for block in resp.content:
            d = _dump(block)
            if block.type == "text":
                r = self.session.rehydrate_text(block.text)
                unknown += r.unknown_tokens
                nb = block.model_copy(update={"text": r.text})
            elif block.type == "tool_use" and block.name not in self.token_space_tools:
                nb = block.model_copy(update={"input": self.session.rehydrate(block.input)})
            else:
                nb = block
            if nb is not block:
                self._originals[_key(_dump(nb))] = d
            new_blocks.append(nb)
        self.last_unknown_tokens = sorted(set(unknown))
        return resp.model_copy(update={"content": new_blocks})

    def _log(self, req, resp, t0, rec, status="ok", error=None):
        usage = getattr(resp, "usage", None) if resp is not None else None
        question = None
        for m in reversed(req.get("messages", [])):
            if m["role"] == "user":
                c = m["content"]
                question = c if isinstance(c, str) else " ".join(
                    b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") or None
                break
        response = [_dump(b) for b in resp.content] if resp is not None else ""
        # thinking signatures are opaque blobs: drop them from logs
        if isinstance(response, list):
            response = [{k: v for k, v in b.items() if k != "signature"} for b in response]
        self.session.log(
            payload={k: v for k, v in req.items() if k in ("system", "messages", "tools", "model")},
            response=response, model=getattr(resp, "model", None) or req.get("model"), question=question,
            t_start=t0, input_tokens=getattr(usage, "input_tokens", None),
            output_tokens=getattr(usage, "output_tokens", None), guard=rec,
            unknown_tokens=self.last_unknown_tokens, status=status, error=error,
        )


class _Messages:
    def __init__(self, v: VeilAnthropic):
        self.v = v

    def create(self, **kw):
        v, s = self.v, self.v.session
        t0 = time.time()
        req = v.redact_request(kw)
        try:
            rec = s.check_egress(req)
        except LeakError as e:
            s.log(payload="[blocked]", response="", model=kw.get("model"), t_start=t0, status="blocked",
                  error=str(e), guard={"passed": False, "findings": e.findings})
            raise
        v.last_request = req
        try:
            if "betas" in req:  # beta features (e.g. server-side fallbacks) live on client.beta
                resp = v._client.beta.messages.create(**req)
            else:
                resp = v._client.messages.create(**req)
        except Exception as e:
            v._log(req, None, t0, rec, status="error", error=f"{type(e).__name__}: {e}"[:500])
            raise
        out = v.rehydrate_response(resp)
        v._log(req, resp, t0, rec)
        return out

    def stream_text(self, **kw):
        """Yield re-hydrated text as it streams; tokens split across chunks are held back."""
        v, s = self.v, self.v.session
        t0 = time.time()
        req = v.redact_request(kw)
        rec = s.check_egress(req)
        v.last_request = req
        sr = s.stream()
        with v._client.messages.stream(**req) as stream:
            for chunk in stream.text_stream:
                out = sr.feed(chunk)
                if out:
                    yield out
            final = stream.get_final_message()
        tail = sr.flush()
        if tail:
            yield tail
        v.last_message = v.rehydrate_response(final)
        v._log(req, final, t0, rec)


def wrap_anthropic(client, session: Session, token_space_tools=()) -> VeilAnthropic:
    return VeilAnthropic(client, session, token_space_tools)

"""Wrapper for OpenAI-style chat clients (OpenAI, Gemini, Azure OpenAI, vLLM, Ollama, LiteLLM...).

Duck-typed: anything with `client.chat.completions.create(messages=[...])` works, including the
`openai` package and the dependency-free `veil.adapters.http_chat.ChatClient`.

    client = veil.wrap_openai_compatible(veil.gemini_client(), session, token_space_tools={"run_python"})
    resp = client.chat.completions.create(model="gemini-3.5-flash-lite", messages=[...])

Same contract as the Anthropic wrapper: redact every message (system, user, assistant, tool results and
tool-call arguments), guard the exact request, call, re-hydrate the reply (text and tool-call arguments,
except tools listed in `token_space_tools`), log. The response is returned as a plain dict.
`last_message_tokenised` keeps exactly what the model wrote, so agent loops can put that (not the
re-hydrated copy) back into the history.
"""
from __future__ import annotations

import copy
import json
import time

from ..entities import LeakError
from ..session import Session


def _as_dict(resp) -> dict:
    return resp.model_dump() if hasattr(resp, "model_dump") else resp


class _Completions:
    def __init__(self, outer: "VeilOpenAICompat"):
        self.o = outer

    def _redact_message(self, m: dict) -> dict:
        s: Session = self.o.session
        m = dict(m)
        use_ner = False if m.get("role") == "system" else None
        if isinstance(m.get("content"), str):
            m["content"] = s.redact_text(m["content"], use_ner=use_ner).text
        elif isinstance(m.get("content"), list):
            m["content"] = [{**p, "text": s.redact_text(p["text"], use_ner=use_ner).text}
                            if p.get("type") == "text" else p for p in m["content"]]
        if m.get("tool_calls"):
            m["tool_calls"] = [
                {**tc, "function": {**tc["function"],
                                    "arguments": json.dumps(s.redact(json.loads(tc["function"]["arguments"] or "{}")))}}
                for tc in m["tool_calls"]
            ]
        return m

    def create(self, **kw):
        o, s = self.o, self.o.session
        t0 = time.time()
        req = dict(kw)
        req["messages"] = [self._redact_message(m) for m in kw.get("messages", [])]
        question = next((m["content"] for m in reversed(req["messages"])
                         if m.get("role") == "user" and isinstance(m.get("content"), str)), None)
        try:
            rec = s.check_egress(req)
        except LeakError as e:
            s.log(payload="[blocked]", response="", model=kw.get("model"), t_start=t0, status="blocked",
                  error=str(e), guard={"passed": False, "findings": e.findings})
            raise
        o.last_request = req
        try:
            resp = o.client.chat.completions.create(**req)
        except Exception as e:
            s.log(payload=req, response="", model=kw.get("model"), question=question, t_start=t0, guard=rec,
                  status="error", error=f"{type(e).__name__}: {e}"[:500])
            raise
        tokenised = _as_dict(resp)
        raw = copy.deepcopy(tokenised)
        unknown: list[str] = []
        for ch in raw.get("choices", []):
            msg = ch.get("message") or {}
            if isinstance(msg.get("content"), str):
                r = s.rehydrate_text(msg["content"])
                unknown += r.unknown_tokens
                msg["content"] = r.text
            for tc in msg.get("tool_calls") or []:
                if tc["function"]["name"] in o.token_space_tools:
                    continue
                args = json.loads(tc["function"]["arguments"] or "{}")
                tc["function"]["arguments"] = json.dumps(s.rehydrate(args))
        choices = tokenised.get("choices") or [{}]
        o.last_message_tokenised = choices[0].get("message") or {}
        o.last_unknown_tokens = sorted(set(unknown))
        usage = raw.get("usage") or {}
        s.log(payload=req, response=tokenised, model=raw.get("model") or kw.get("model"), question=question,
              t_start=t0, input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
              guard=rec, unknown_tokens=o.last_unknown_tokens)
        return raw


class _Chat:
    def __init__(self, outer):
        self.completions = _Completions(outer)


class VeilOpenAICompat:
    def __init__(self, client, session: Session, token_space_tools=()):
        self.client, self.session = client, session
        self.token_space_tools = set(token_space_tools)
        self.last_request: dict | None = None
        self.last_message_tokenised: dict = {}
        self.last_unknown_tokens: list[str] = []
        self.chat = _Chat(self)


def wrap_openai_compatible(client, session: Session, token_space_tools=()) -> VeilOpenAICompat:
    return VeilOpenAICompat(client, session, token_space_tools)

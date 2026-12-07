"""Test doubles: a scripted stand-in for the Anthropic client that records every request.

Used by the leakage test-suite (and by the demo's "simulated model" mode when no API key
is configured). It behaves like a messy real agent on purpose: it mangles tokens
("Person 1", "PERSON-2", "PERSON\\_003") and invents one that does not exist (PERSON_999).
"""
from __future__ import annotations

import json
import re
import uuid

from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

TOK = re.compile(r"\b([A-Z]+)_(\d{3})\b")


def _msg(content, stop_reason, model="scripted-analyst"):
    return Message.model_construct(
        id="msg_" + uuid.uuid4().hex[:12], type="message", role="assistant", model=model, content=content,
        stop_reason=stop_reason, stop_sequence=None, usage=Usage.model_construct(input_tokens=1200, output_tokens=300),
    )


def _final_text(out: str) -> str:
    """The scripted final answer: picks tokens from the tool output, mangles some, invents PERSON_999."""
    people = [m.group() for m in re.finditer(r"\bPERSON_\d{3}\b", out)][:3]
    phones = [m.group() for m in re.finditer(r"\b(?:PHONE|EMAIL)_\d{3}\b", out)][:3]
    amounts = re.findall(r"\b\d{5,7}(?:\.\d)?\b", out)[:3]
    lines = []
    mangle = [lambda t: t, lambda t: "Person " + str(int(t.split("_")[1])), lambda t: t.replace("_", "\\_")]
    for i, p in enumerate(people):
        contact = phones[i] if i < len(phones) else "n/a"
        amt = amounts[i] if i < len(amounts) else "?"
        lines.append(f"{i + 1}. {mangle[i % 3](p)} — overdue ₹{amt}, contact {contact.replace('_', '-') if i == 1 else contact}")
    return "Top customers by overdue amount:\n" + "\n".join(lines) + "\n\n(Also check PERSON_999.)"


_CODE = (
    "name_col = [c for c in df.columns if 'name' in c.lower()][0]\n"
    "amt = [c for c in df.columns if 'overdue' in c.lower()][0]\n"
    "ph = [c for c in df.columns if c.lower() in ('mobile','phone')][0]\n"
    "g = df.groupby(name_col).agg(total=(amt,'sum'), phone=(ph,'first')).sort_values('total', ascending=False).head(3)\n"
    "import matplotlib.pyplot as plt\n"
    "g['total'].plot.bar(title='Top overdue: ' + ', '.join(g.index)); save_chart('top_overdue')\n"
    "save_file(g.reset_index(), 'top3.csv')\n"
    "print(g.to_string())"
)


class _Messages:
    def __init__(self, outer):
        self.o = outer

    def create(self, **kw):
        self.o.requests.append(json.loads(json.dumps(kw, default=lambda x: x.model_dump() if hasattr(x, "model_dump") else str(x))))
        msgs = kw["messages"]
        last = msgs[-1]
        content = last["content"]
        if isinstance(content, list) and content and content[0].get("type") == "tool_result":
            out = content[0]["content"] if isinstance(content[0]["content"], str) else json.dumps(content[0]["content"])
            return _msg([TextBlock(type="text", text=_final_text(out), citations=None)], "end_turn")
        code = _CODE
        return _msg([
            TextBlock(type="text", text="Let me compute that.", citations=None),
            ToolUseBlock(type="tool_use", id="toolu_" + uuid.uuid4().hex[:10], name="run_python", input={"code": code}),
        ], "tool_use")


class ScriptedClaude:
    def __init__(self):
        self.requests: list[dict] = []
        self.messages = _Messages(self)

        class _Beta:  # mimic client.beta.messages
            pass

        self.beta = _Beta()
        self.beta.messages = self.messages


class ScriptedChat:
    """The same scripted, misbehaving analyst, speaking the OpenAI chat-completions format (for ChatAnalyst)."""

    def __init__(self):
        self.requests: list[dict] = []
        outer = self

        class _Completions:
            def create(self, **kw):
                outer.requests.append(json.loads(json.dumps(kw, default=str)))
                last = kw["messages"][-1]
                usage = {"prompt_tokens": 1200, "completion_tokens": 300}
                if last.get("role") == "tool":
                    msg = {"role": "assistant", "content": _final_text(last["content"])}
                    return {"model": "scripted-chat", "usage": usage,
                            "choices": [{"index": 0, "finish_reason": "stop", "message": msg}]}
                call = {"id": "call_" + uuid.uuid4().hex[:10], "type": "function", "index": 0,
                        "function": {"name": "run_python", "arguments": json.dumps({"code": _CODE})},
                        "extra_content": {"google": {"thought_signature": "c2lnbmF0dXJl"}}}
                msg = {"role": "assistant", "content": None, "tool_calls": [call]}
                return {"model": "scripted-chat", "usage": usage,
                        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": msg}]}

        class _Chat:
            completions = _Completions()

        self.chat = _Chat()

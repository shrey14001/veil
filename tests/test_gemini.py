"""Gemini / OpenAI-compatible path: same guarantees as the Claude path, no network needed."""
import json
from pathlib import Path

import httpx
import pandas as pd
import pytest

import veil
from veil.adapters.http_chat import ChatAPIError, ChatClient
from veil.agent import ChatAnalyst, resolve_provider
from veil.audit import JsonlSink
from veil.testing import ScriptedChat

from conftest import DATA, find_leaks


def test_chat_analyst_round_trip_no_leak(tmp_path, ground_truth):
    fake = ScriptedChat()
    s = veil.Session(vault_path=tmp_path / "v.db", sink=JsonlSink(tmp_path / "logs"))
    a = ChatAnalyst(session=s, client=fake, model="gemini-test", out_dir=tmp_path / "out")
    a.load((DATA / "customers.xlsx").read_bytes(), "customers.xlsx")
    r = a.ask("Who are the top 3 customers by overdue amount, and how do we contact them?")
    a.close()

    sent = json.dumps(fake.requests, ensure_ascii=False)
    assert find_leaks(sent, ground_truth) == [] and "PERSON_" in sent
    logs = "".join(p.read_text() for p in (tmp_path / "logs").glob("*.jsonl"))
    assert logs and find_leaks(logs, ground_truth) == []

    # second request carries the model's tool call back verbatim (tokens + Gemini thought signature)
    second = fake.requests[1]["messages"]
    assistant = next(m for m in second if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"]
    assert "index" not in assistant["tool_calls"][0]
    assert second[-1]["role"] == "tool" and "PERSON_" in second[-1]["content"]

    df = pd.read_excel(DATA / "customers.xlsx")
    assert sum(n in r.answer for n in df["Customer Name"].unique()) >= 3
    assert "Person " not in r.answer and r.unknown_tokens == ["PERSON_999"]
    assert "PERSON_" in r.answer_tokenised and len(r.payloads) == 2
    assert r.charts and Path(r.files[0]["user"]).exists() and "PERSON_" not in Path(r.files[0]["user"]).read_text()


def test_wrapper_rehydrates_real_space_tools_only(tmp_path):
    s = veil.Session(vault_path=tmp_path / "v.db")
    tok = s.redact_text("mail ramesh.iyer@example.com").text.split()[-1]

    class Echo:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    call = lambda name: {"id": name, "type": "function",  # noqa: E731
                                         "function": {"name": name, "arguments": json.dumps({"to": tok})}}
                    return {"choices": [{"message": {"role": "assistant", "content": f"sent to {tok}",
                                                     "tool_calls": [call("send_email"), call("run_python")]}}]}

    c = veil.wrap_openai_compatible(Echo(), s, token_space_tools={"run_python"})
    out = c.chat.completions.create(model="m", messages=[{"role": "user", "content": "email ramesh.iyer@example.com"}])
    msg = out["choices"][0]["message"]
    assert msg["content"] == "sent to ramesh.iyer@example.com"
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"])["to"] == "ramesh.iyer@example.com"
    assert json.loads(msg["tool_calls"][1]["function"]["arguments"])["to"] == tok  # token-space tool keeps tokens
    assert c.last_message_tokenised["content"] == f"sent to {tok}"
    assert "ramesh.iyer" not in json.dumps(c.last_request)


def test_http_chat_client_shape_and_retry(monkeypatch):
    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "0"})
        if json.loads(req.content)["model"] == "bad":
            return httpx.Response(400, json=[{"error": {"message": "model not found"}}])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    c = ChatClient("https://example.test/v1beta/openai/", "k-123")
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    assert c.chat.completions.create(model="m", messages=[])["choices"][0]["message"]["content"] == "ok"
    assert str(calls[-1].url) == "https://example.test/v1beta/openai/chat/completions"
    assert calls[-1].headers["authorization"] == "Bearer k-123"
    with pytest.raises(ChatAPIError, match="model not found"):
        c.chat.completions.create(model="bad", messages=[])


def test_provider_selection(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY", "VEIL_PROVIDER"):
        monkeypatch.delenv(k, raising=False)
    assert resolve_provider() is None
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    assert resolve_provider() == "gemini"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert resolve_provider() == "anthropic"
    monkeypatch.setenv("VEIL_PROVIDER", "gemini")
    assert resolve_provider() == "gemini"

    from fastapi.testclient import TestClient

    from veil.server.app import app

    cfg = TestClient(app, base_url="http://127.0.0.1:8765").get("/api/config").json()
    assert cfg["provider"] == "gemini" and cfg["model"].startswith("gemini")

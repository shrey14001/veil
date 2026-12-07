"""Leakage test-suite: prove no planted raw PII value ever leaves the boundary.

The sample dataset (data/customers.xlsx) is generated together with ground_truth.json, the list
of every raw PII value planted in it, including the tricky ones inside free text. These tests
push the dataset through every egress path and assert that none of those values appears in
(1) what the LLM received, (2) the session logs, (3) the vault file on disk.
"""
import json
from pathlib import Path

import pandas as pd
import pytest

import veil
from veil.adapters.anthropic import wrap_anthropic
from veil.agent import Analyst
from veil.audit import JsonlSink
from veil.testing import ScriptedClaude

from conftest import DATA, find_leaks


def test_redacted_table_contains_no_planted_pii(session, ground_truth):
    df = pd.read_excel(DATA / "customers.xlsx")
    red, _ = session.redact_dataframe(df)
    leaks = find_leaks(red.to_csv(index=False), ground_truth)
    assert leaks == [], f"{len(leaks)} raw values survived redaction: {leaks[:10]}"


def test_redacted_docx_contains_no_planted_pii(session, ground_truth):
    data = (DATA / "complaints.docx").read_bytes()
    out, name, _ = session.redact_file(data, "complaints.docx")
    assert find_leaks(out.decode(), ground_truth) == []


def test_agent_round_trip_no_leak_and_correct_rehydration(tmp_path, ground_truth):
    fake = ScriptedClaude()
    s = veil.Session(vault_path=tmp_path / "v.db", sink=JsonlSink(tmp_path / "logs"))
    a = Analyst(session=s, client=fake, out_dir=tmp_path / "out")
    a.load((DATA / "customers.xlsx").read_bytes(), "customers.xlsx")
    r = a.ask("Who are the top 3 customers by overdue amount, and how do we contact them?")
    a.close()

    # 1. what the LLM actually received
    sent = json.dumps(fake.requests, ensure_ascii=False)
    assert find_leaks(sent, ground_truth) == []
    assert "PERSON_" in sent  # it did get the tokenised data
    # 2. logs
    logs = "".join(p.read_text() for p in (tmp_path / "logs").glob("*.jsonl"))
    assert logs and find_leaks(logs, ground_truth) == []
    # 3. the answer is re-hydrated, mangled tokens fixed, invented token flagged
    df = pd.read_excel(DATA / "customers.xlsx")
    top = (df.assign(n=df["Customer ID"]).groupby("n")["Overdue Amount (INR)"].sum()
           .sort_values(ascending=False).head(3))
    assert "PERSON_0" not in r.answer and "Person " not in r.answer
    assert r.unknown_tokens == ["PERSON_999"]
    names_in_answer = [n for n in df["Customer Name"].unique() if n in r.answer]
    assert len(names_in_answer) >= 3
    # 4. chart + file outputs: agent copy tokenised, user copy real
    assert r.charts and Path(r.charts[0]["user"]).exists()
    f = r.files[0]
    assert "PERSON_" in Path(f["agent"]).read_text()
    assert "PERSON_" not in Path(f["user"]).read_text()


def test_guard_blocks_a_leaky_payload(session):
    session.redact_text("Customer Ramesh Iyer, ph 98765 43210")

    class Boom:
        class messages:
            @staticmethod
            def create(**kw):
                raise AssertionError("must never be called")

    client = wrap_anthropic(Boom(), session)
    # simulate a bug: a tool result that somehow carries the raw phone in a non-text block
    with pytest.raises(veil.LeakError) as e:
        session.check_egress({"messages": [{"role": "user", "content": "number is 9876543210"}]})
    assert e.value.findings[0]["type"] == "PHONE"
    assert "9876543210" not in str(e.value)  # the error itself never echoes the value


def test_guard_catches_formatting_variants(session):
    session.redact_text("Ramesh Iyer 98765 43210 ramesh@x.com")
    for leak in ["+91-98765-43210", "RAMESH IYER", "Ramesh@X.com", "0 98765 43210"]:
        assert session.guard.scan(leak), leak


def test_tool_inputs_rehydrated_and_results_redacted(session):
    """SDK contract: local tools get real values; their results are re-tokenised before going back."""
    from veil.testing import _msg
    from anthropic.types import ToolUseBlock

    session.redact_text("Email Arun Gupta at arun@xyz.com")
    sent = []

    class C:
        class messages:
            @staticmethod
            def create(**kw):
                sent.append(kw)
                if len(sent) == 1:
                    return _msg([ToolUseBlock(type="tool_use", id="t1", name="lookup_crm",
                                              input={"email": "EMAIL_001"})], "tool_use")
                return _msg([], "end_turn")

    client = wrap_anthropic(C(), session)
    r = client.messages.create(model="m", max_tokens=10, messages=[{"role": "user", "content": "find arun@xyz.com"}])
    tool_input = r.content[0].input
    assert tool_input == {"email": "arun@xyz.com"}  # local tool sees the real value
    crm_result = "Arun Gupta, last paid 12 Nov, phone 98111 22333"  # local tool returns raw PII
    client.messages.create(model="m", max_tokens=10, messages=[
        {"role": "user", "content": "find arun@xyz.com"},
        {"role": "assistant", "content": r.content},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": crm_result}]},
    ])
    second = json.dumps(sent[1])
    assert "Arun Gupta" not in second and "98111" not in second and "arun@xyz.com" not in second
    # history fidelity: the assistant turn is sent back exactly as the model produced it (tokens)
    assert sent[1]["messages"][1]["content"][0]["input"] == {"email": "EMAIL_001"}


def test_vault_file_has_no_plaintext(tmp_path):
    s = veil.Session(vault_path=tmp_path / "v.db", sink=JsonlSink(tmp_path / "l"))
    s.redact_text("Ramesh Iyer 98765 43210 ramesh@xyz.com")
    s.vault.close()
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("v.db*"))
    for v in (b"Ramesh", b"9876543210", b"98765 43210", b"ramesh@xyz.com"):
        assert v not in raw


def test_vault_persists_and_namespaces_isolate(tmp_path):
    v1 = veil.Vault(tmp_path / "v.db", namespace="a")
    s1 = veil.Session(vault=v1, sink=JsonlSink(tmp_path / "l"))
    t = s1.redact_text("Ramesh Iyer").text
    v2 = veil.Vault(tmp_path / "v.db", namespace="a")
    assert veil.Session(vault=v2, sink=JsonlSink(tmp_path / "l")).rehydrate_text(t).text == "Ramesh Iyer"
    v3 = veil.Vault(tmp_path / "v.db", namespace="b")
    assert veil.Session(vault=v3, sink=JsonlSink(tmp_path / "l")).rehydrate_text(t).text == t


def test_known_first_name_does_not_split_a_new_full_name(tmp_path):
    """'Rohan' belongs to a known customer; 'Rohan Sharma' is someone new. The surname must not leak,
    and the new person must not be merged into the known one."""
    s = veil.Session(vault_path=tmp_path / "v.db", sink=JsonlSink(tmp_path / "l"))
    known = s.redact_text("Customer Rohan Mehta paid on time.").text
    r = s.redact_text("Customer Name: Rohan Sharma\nEmail: rohan.sharma@example.com")
    assert "Sharma" not in r.text and "Rohan" not in r.text
    new_tok = next(e.token for e in r.entities if e.type == "PERSON")
    assert new_tok not in known
    assert s.rehydrate_text(r.text).text.startswith("Customer Name: Rohan Sharma")


def test_known_two_word_name_inside_a_three_word_name(tmp_path):
    """'Priya Nair' is known; 'Priya Nair Sharma' is someone else. Every part of the longer name is redacted,
    whether the detectors report it whole or as overlapping pieces ('Priya Nair' + 'Nair Sharma')."""
    s = veil.Session(vault_path=tmp_path / "v.db", sink=JsonlSink(tmp_path / "l"))
    s.redact_text("Customer Priya Nair paid on time.")
    for text in ["Dear Priya Nair Sharma, call +91-98111-22333", "Hi Priya Nair Sharma, your policy was updated",
                 "Rohan Mysore Sharma paid"]:
        out = s.redact_text(text).text
        assert not any(w in out for w in ("Priya", "Nair", "Sharma", "Rohan", "Mysore")), out

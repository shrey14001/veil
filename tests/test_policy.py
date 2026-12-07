"""The policy layer: what used to be hard-coded is now data, and every knob is exercised here."""
import pandas as pd
import pytest

import veil
from veil.ner import NerBackend, register_ner_backend
from veil.policy import PolicyError, load_policy
from veil.tabular import profile
from veil.validators import gstin_valid, luhn_valid, mod97_valid, verhoeff_check_digit, verhoeff_valid

GSTIN_OK = "27AAPFU0939F1ZV"  # synthetic, valid check character
GSTIN_BAD = "27AAPFU0939F1ZA"


def sess(tmp_path, policy):
    return veil.Session(vault_path=tmp_path / "v.db", policy=policy)


def test_default_policy_matches_built_in_behaviour():
    p = load_policy()
    assert [r.type for r in p.recognizers] == ["EMAIL", "UPI", "PAN", "AADHAAR", "CARD", "ACCOUNT", "PHONE",
                                               "IPADDR", "DOB", "ADDRESS"]
    assert p.review_threshold == 0.8 and p.k == 3
    assert "ramesh" in p.dictionaries["first_names"] and "mysore" in p.dictionaries["cities"]
    assert p.describe()["columns"][0]["type"] == "AADHAAR"


def test_named_validators():
    base = "23456789012"
    assert verhoeff_valid(base + verhoeff_check_digit(base))
    assert luhn_valid("4111 1111 1111 1111") and not luhn_valid("4111 1111 1111 1112")
    assert mod97_valid("GB82 WEST 1234 5698 7654 32")
    assert gstin_valid(GSTIN_OK) and not gstin_valid(GSTIN_BAD)


def test_custom_identifier_round_trip_and_guard(tmp_path):
    s = sess(tmp_path, {"custom": [{
        "type": "EMPID", "patterns": [{"regex": r"\bEMP-?\d{6}\b", "confidence": 0.75}],
        "context": ["employee", "staff id"], "context_confidence": 0.95, "normalize": "compact_upper",
        "columns": [r"employee (id|code|no)"], "strong": True}]})
    r = s.redact_text("Employee EMP-104233 escalated; also emp104233 in lower case? no: EMP104233.")
    assert "EMP-104233" not in r.text and "EMP104233" not in r.text
    toks = {e.token for e in r.entities if e.type == "EMPID"}
    assert toks == {"EMPID_001"}  # both spellings normalise to one token
    ent = next(e for e in r.entities if e.type == "EMPID")
    assert ent.confidence == 0.95  # context word "Employee" nearby
    assert s.rehydrate_text("Ask EMPID_001 / EMPID-1 / Empid 1").text == "Ask EMP-104233 / EMP-104233 / Empid 1"
    with pytest.raises(veil.LeakError):
        s.check_egress({"messages": [{"content": "id EMP-104233"}]})
    # header hint + value sampling in spreadsheets
    df = pd.DataFrame({"Employee Code": ["EMP-100001", "EMP-100002"], "Col7": ["EMP-200001", "EMP-200002"]})
    plans = {p.column: (p.kind, p.pii_type) for p in profile(df, s.policy)}
    assert plans == {"Employee Code": ("tokenise", "EMPID"), "Col7": ("tokenise", "EMPID")}


def test_custom_identifier_with_validator(tmp_path):
    s = sess(tmp_path, {"custom": [{"type": "GSTIN", "validator": "gstin", "patterns": [
        {"regex": r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", "confidence": 0.9}]}]})
    r = s.redact_text(f"Vendor GST {GSTIN_OK}, typo'd copy {GSTIN_BAD}")
    assert GSTIN_OK not in r.text and GSTIN_BAD in r.text  # only the checksum-valid one is an identifier


def test_dictionary_recognizer_exact_and_fuzzy(tmp_path):
    s = sess(tmp_path, {"custom": [{"type": "PROJECT", "terms": ["Project Falcon"], "fuzzy": 85}]})
    r = s.redact_text("Status of project falcon and Projekt Falcon? Unrelated: falconry club.")
    assert r.text.count("PROJECT_001") == 2 and "falconry" in r.text  # near-miss joins the canonical token
    assert s.rehydrate_text("PROJECT_001").text == "Project Falcon"
    with pytest.raises(veil.LeakError):  # the misspelling is now a known alias too
        s.check_egress("about Projekt Falcon")


def test_keep_action_disables_a_type(tmp_path):
    s = sess(tmp_path, {"types": {"IPADDR": {"action": "keep"}}})
    assert "10.2.3.4" in s.redact_text("login from 10.2.3.4 by ramesh@x.com").text
    df = pd.DataFrame({"IP Address": ["10.0.0.1", "10.0.0.2"]})
    assert profile(df, s.policy)[0].kind.startswith("keep")


def test_ignore_terms_and_patterns(tmp_path):
    s = sess(tmp_path, {"ignore": {"terms": ["Lakshmi Iyer"], "patterns": [r"support@acme\.in"]}})
    r = s.redact_text("Smt. Lakshmi Iyer said mail support@acme.in or ravi@acme.in")
    assert "Lakshmi Iyer" in r.text and "support@acme.in" in r.text and "ravi@acme.in" not in r.text


def test_review_threshold_and_priority(tmp_path):
    s = sess(tmp_path, {"review_threshold": 0.9})
    e = next(e for e in s.redact_text("reach me 98765 43210 please").entities if e.type == "PHONE")
    assert e.confidence == 0.95 and not e.uncertain
    e = next(e for e in s.redact_text("number 98765 43210").entities if e.type == "PHONE")
    assert e.confidence == 0.86 and e.uncertain  # below this policy's 0.9, though above the default 0.8


def test_generalise_and_k_anonymity_settings(tmp_path):
    s = sess(tmp_path, {"generalise": {"AGE": {"method": "age_band", "width": 5}, "PIN": {"method": "prefix", "keep": 2}},
                        "k_anonymity": {"k": 1, "ladder": []}})
    df = pd.DataFrame({"Age": [37, 52], "Pincode": ["560038", "110001"], "Amount": [1, 2]})
    out, rep = s.redact_dataframe(df)
    assert list(out["Age"]) == ["35-39", "50-54"] and list(out["Pincode"]) == ["56xxxx", "11xxxx"]
    assert rep["k_anonymity"]["actions"] == []


def test_invalid_policy_reports_every_problem():
    with pytest.raises(PolicyError) as ei:
        load_policy({
            "review_threshold": 3,
            "types": {"PHONE": {"action": "shred"}, "NOPE": {"action": "keep"}},
            "custom": [
                {"type": "lower", "patterns": ["x"]},
                {"type": "BADVAL", "validator": "crc99", "patterns": ["\\d+"]},
                {"type": "SLOWRX", "patterns": [{"regex": "(a+)+$"}]},
                {"type": "BROKEN", "patterns": [{"regex": "("}]},
            ],
            "ner": {"backend": "magic"},
        })
    msg = " | ".join(ei.value.problems)
    for needle in ("review_threshold", "action 'shred'", "types.NOPE", "custom[0]", "unknown validator 'crc99'",
                   "catastrophic backtracking", "invalid regex", "ner.backend 'magic'"):
        assert needle in msg, needle


def test_pluggable_ner_backend(tmp_path):
    class Fake(NerBackend):
        name = "fake"
        available = True

        def people(self, text):
            i = text.find("Zubin Contractor")
            return [(i, i + 16, "Zubin Contractor", 0.97)] if i >= 0 else []

    register_ner_backend("fake", lambda cfg: Fake())
    s = sess(tmp_path, {"ner": {"backend": "fake"}})
    r = s.redact_text("escalated by zubin; ping Zubin Contractor")
    e = next(e for e in r.entities if e.source == "ner")
    assert e.confidence == 0.9 and "Zubin Contractor" not in r.text  # model score, capped at 0.9


def test_policy_file_is_merged_over_default(tmp_path):
    f = tmp_path / "acme.yaml"
    (tmp_path / "names.txt").write_text("# extra given names\nzubin\n")
    f.write_text("name: acme\ndictionaries:\n  first_names: [names.txt]\ncolumns:\n"
                 "  - {match: '\\bphone\\b', type: PERSON}\n")
    p = load_policy(f)
    assert p.name == "acme" and "zubin" in p.dictionaries["first_names"] and "ramesh" in p.dictionaries["first_names"]
    assert p.column_rules[0].type == "PERSON"  # custom column rules are checked first
    assert len(p.recognizers) == 10


def test_honorific_names_are_redacted_whole(tmp_path):
    s = sess(tmp_path, None)
    t = s.redact_text("Neighbour Mrs. Sunita D'Souza and Smt. Lakshmi Iyer; Mr. R Iyer; Dr. Anil K. Sharma").text
    for leftover in ("Souza", "Iyer", "Sharma", "Sunita", "Lakshmi"):
        assert leftover not in t, t


def test_server_exposes_policy_and_token_types():
    from fastapi.testclient import TestClient

    from veil.server.app import app

    c = TestClient(app, base_url="http://127.0.0.1:8765")
    h = c.get("/v1/health").json()
    assert "PERSON" in h["token_types"] and h["policy"]
    d = c.get("/v1/policy").json()
    assert {r["type"] for r in d["recognizers"]} >= {"AADHAAR", "PHONE"}


def test_organisation_column_is_not_people(tmp_path):
    """Company names often look like people ("Mehta Traders"); a column headed Organization is not PII."""
    import pandas as pd
    from veil.tabular import profile

    orgs = ["Mehta Traders", "Ravi Kumar Associates", "Sharma Logistics", "Iyer Holdings", "Patel Exports"] * 20
    df = pd.DataFrame({"Document_ID": [f"DOC{i:04d}" for i in range(100)], "Organization": orgs,
                       "Customer Name": ["Ramesh Iyer", "Priya Nair", "Arjun Verma", "Kavita Rao", "Rohan Mehta"] * 20})
    plan = {p.column: p for p in profile(df)}
    assert plan["Organization"].kind != "tokenise"
    assert plan["Customer Name"].kind == "tokenise" and plan["Customer Name"].pii_type == "PERSON"


def test_redact_file_endpoint_applies_values_the_user_added():
    import io
    import json as _json

    import pandas as pd
    from fastapi.testclient import TestClient

    from veil.server.app import app

    buf = io.BytesIO()
    pd.DataFrame({"Ticket": ["T1", "T2"], "Comment": ["Escalated by Project Falcon team", "Falcon renewal pending"]}).to_csv(buf, index=False)
    c = TestClient(app)
    r = c.post("/v1/redact-file", files={"file": ("t.csv", buf.getvalue())},
               data={"site": "test-extra", "extra": _json.dumps([{"value": "Project Falcon", "type": "PERSON"}])})
    assert r.status_code == 200
    import base64
    out = base64.b64decode(r.json()["content_b64"]).decode()
    assert "Project Falcon" not in out

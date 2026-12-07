import pytest

from veil.recognizers import find_patterns, normalize_name, normalize_phone, verhoeff_check_digit, verhoeff_valid


def types(text):
    return sorted({e.type for e in find_patterns(text)})


@pytest.mark.parametrize("raw", ["+91 98765 43210", "098765-43210", "9876543210", "+91-98765-43210",
                                 "(+91) 987 654 3210", "0091 9876543210"])
def test_phone_formats_normalise_to_one_key(raw):
    assert normalize_phone(raw) == "9876543210"


@pytest.mark.parametrize("raw", ["Ramesh Iyer", "Iyer, Ramesh", "Mrs. Iyer, Ramesh", "Mr Ramesh Iyer",
                                 "Iyer, Dr. Ramesh", "  ramesh   IYER "])
def test_name_spellings_normalise_to_one_key(raw):
    assert normalize_name(raw) == "ramesh iyer"


def test_phone_in_brackets_keeps_the_bracket():
    ents = [e for e in find_patterns("his wife (98201 44321) says") if e.type == "PHONE"]
    assert [e.text for e in ents] == ["98201 44321"]
    area = [e for e in find_patterns("office (022) 2345 6789") if e.type == "PHONE"]
    assert area and area[0].text.startswith("(022)")


def test_phone_not_confused_with_dates_amounts_ids():
    assert "PHONE" not in types("Paid 4,20,000 on 2024-03-15, loan LN-2023-000456, ref 123456789012")


def test_aadhaar_requires_checksum_or_context():
    base = "23456789012"
    good = base + verhoeff_check_digit(base)
    assert verhoeff_valid(good)
    assert "AADHAAR" in types(f"id {good[:4]} {good[4:8]} {good[8:]}")
    bad = base + str((int(verhoeff_check_digit(base)) + 1) % 10)
    assert "AADHAAR" not in types(f"settlement ref {bad}")
    # explicit context still catches a mistyped Aadhaar (flagged uncertain)
    ents = [e for e in find_patterns(f"Aadhaar: {bad}") if e.type == "AADHAAR"]
    assert ents and ents[0].uncertain


def test_pan_card_upi_email_ip():
    t = "PAN ABCPK1234F, card 4111 1111 1111 1111, pay ramesh.k@okaxis. Mail RAMESH@GMAIL.COM from 10.2.3.4"
    assert {"PAN", "CARD", "UPI", "EMAIL", "IPADDR"} <= set(types(t))


def test_upi_at_sentence_end_is_caught():
    assert "UPI" in types("Paid via UPI vikram44@okicici. Balance pending.")


def test_address_in_free_text():
    assert "ADDRESS" in types("Field visit to Flat 12B, 45 MG Road, Indiranagar, Bengaluru 560038. Door locked.")


def test_names_in_free_text(session):
    r = session.redact_text("Spoke to Mr. Anand Krishnan; his wife Meena Krishnan is guarantor. Advocate Mehta drafted it.")
    assert "Anand" not in r.text and "Meena" not in r.text and "Mehta" not in r.text
    assert r.text.count("PERSON_") == 3


def test_city_and_cityname_surname(session):
    session.redactor.register("PERSON", "Rohan Mysore")
    r = session.redact_text("Rohan Mysore moved from Mysore to Pune.")
    assert r.text.startswith("PERSON_001 moved from Mysore to Pune")


def test_variant_spellings_link_to_one_token(session):
    t1 = session.redactor.register("PERSON", "Ramesh Iyer")
    assert session.redactor.register("PERSON", "R. Iyer") == t1
    assert session.redactor.register("PERSON", "Iyer, Ramesh") == t1
    assert session.redactor.register("PERSON", "Dr. Ramesh  Iyer") == t1
    assert session.redactor.register("PERSON", "Ramesh Iyre") == t1  # typo


def test_ambiguous_variant_gets_its_own_token(session):
    a = session.redactor.register("PERSON", "Priya Nair")
    b = session.redactor.register("PERSON", "Prakash Nair")
    r = session.redact_text("Spoke to P. Nair about both loans.")
    assert "Nair" not in r.text
    tok = [e.token for e in r.entities if e.type == "PERSON"][0]
    assert tok not in (a, b)


def test_record_linkage_by_shared_phone(session):
    ph = session.redactor.register("PHONE", "98765 43210")
    p = session.redactor.register("PERSON", "Ramesh Iyer", context_tokens=[ph])
    session.redactor.note_row_links([ph], p)
    # a different spelling that is only *compatible* via the shared phone
    assert session.redactor.register("PERSON", "R Iyer", context_tokens=[ph]) == p


def test_same_value_same_token_everywhere(session):
    a = session.redact_text("call 98765 43210").text
    b = session.redact_text("or +91-98765-43210 / 098765 43210").text
    assert a == "call PHONE_001" and b == "or PHONE_001 / PHONE_001"


def test_dataframe_plan(session):
    import pandas as pd

    df = pd.read_excel("data/customers.xlsx")
    red, rep = session.redact_dataframe(df)
    plan = {c["column"]: (c["kind"], c["pii_type"]) for c in rep["columns"]}
    assert plan["Customer Name"] == ("tokenise", "PERSON")
    assert plan["Mobile"] == ("tokenise", "PHONE")
    assert plan["DOB"][0] == "generalise"
    assert plan["Overdue Amount (INR)"][0] == "keep"
    assert plan["Collection Notes"][0] == "scan"
    assert "age_band" in red.columns and "DOB" not in red.columns
    # all three spellings of Ramesh Iyer collapse to one token (record linkage via customer id / phone)
    assert red.loc[:2, "Customer Name"].nunique() == 1
    assert pd.api.types.is_numeric_dtype(red["Overdue Amount (INR)"])


def test_company_names_are_not_people(tmp_path):
    import veil
    from veil.audit import JsonlSink

    s = veil.Session(vault_path=tmp_path / "v.db", sink=JsonlSink(tmp_path / "l"))
    r = s.redact_text("Vendors: Anand Ltd, Ganesh Group and Karan Pvt. Ltd. Contact Ramesh Iyer.")
    assert "Anand Ltd" in r.text and "Ganesh Group" in r.text and "Karan Pvt" in r.text
    assert "Ramesh Iyer" not in r.text

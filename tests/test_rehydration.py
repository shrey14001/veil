import io

import pandas as pd
import pytest

from veil.rehydrate import Rehydrator, StreamRehydrator

MAP = {"PERSON_017": "Ramesh Iyer", "PHONE_004": "+91 98765 43210", "EMAIL_022": "arun@xyz.com",
       "PERSON_002": "Arun Gupta", "ACCOUNT_005": "55123456789"}
R = Rehydrator(MAP.get)


@pytest.mark.parametrize("variant", ["PERSON_017", "PERSON_17", "person_017", "PERSON-17", "PERSON#017",
                                     "PERSON\\_017", "Person 17", "PERSON 17", "**PERSON_017**"])
def test_token_variants(variant):
    assert "Ramesh Iyer" in R(f"Top: {variant}.")


def test_prose_is_not_mistaken_for_tokens():
    assert R("account 5 days late, phone 4 times, card 2 issued") == "account 5 days late, phone 4 times, card 2 issued"


def test_unknown_tokens_reported_not_guessed():
    r = R.text("PERSON_017 and PERSON_999")
    assert r.text == "Ramesh Iyer and PERSON_999"
    assert r.unknown_tokens == ["PERSON_999"]


def test_possessive_and_punctuation():
    assert R("PERSON_017's phone is PHONE_004.") == "Ramesh Iyer's phone is +91 98765 43210."


@pytest.mark.parametrize("cut", range(1, 30))
def test_stream_never_splits_tokens(cut):
    text = "Call PERSON_017 at PHONE_004 now, then Person 2."
    sr = StreamRehydrator(R)
    out = sr.feed(text[:cut]) + sr.feed(text[cut:]) + sr.flush()
    assert out == "Call Ramesh Iyer at +91 98765 43210 now, then Arun Gupta."


def test_stream_char_by_char():
    text = "PERSON_017 (PHONE_004), PERSON_002 (EMAIL_022)"
    sr = StreamRehydrator(R)
    out = "".join(sr.feed(c) for c in text) + sr.flush()
    assert out == "Ramesh Iyer (+91 98765 43210), Arun Gupta (arun@xyz.com)"


def test_json_and_dataframe():
    assert R.obj({"top": ["PERSON_017", {"c": "PHONE_004"}]}) == {"top": ["Ramesh Iyer", {"c": "+91 98765 43210"}]}
    df = pd.DataFrame({"PERSON_017": [1], "who": ["PERSON_002"]}, index=["EMAIL_022"])
    out = R.dataframe(df)
    assert list(out.columns) == ["Ramesh Iyer", "who"] and out.iloc[0, 1] == "Arun Gupta"
    assert out.index[0] == "arun@xyz.com"


def test_xlsx_and_csv_files():
    df = pd.DataFrame({"name": ["PERSON_017", "PERSON_002"], "acct": ["ACCOUNT_005", "x"]})
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    back = pd.read_excel(io.BytesIO(R.file_bytes(buf.getvalue(), "out.xlsx")))
    assert back["name"].tolist() == ["Ramesh Iyer", "Arun Gupta"]
    assert b"Ramesh Iyer" in R.file_bytes(df.to_csv(index=False).encode(), "out.csv")


def test_docx_file():
    import docx

    d = docx.Document()
    p = d.add_paragraph("Dear ")
    p.add_run("PERSON_")
    p.add_run("017, please call.")  # token split across runs
    buf = io.BytesIO()
    d.save(buf)
    out = docx.Document(io.BytesIO(R.file_bytes(buf.getvalue(), "x.docx")))
    assert "Dear Ramesh Iyer, please call." in out.paragraphs[0].text


def test_matplotlib_chart_labels():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots()
    ax.bar(["PERSON_017", "PERSON_002"], [3, 2], label="PERSON_017 trend")
    ax.set_title("Overdue for PERSON_017")
    ax.legend()
    R.figure(fig)
    assert ax.get_title() == "Overdue for Ramesh Iyer"
    assert [t.get_text() for t in ax.get_xticklabels()] == ["Ramesh Iyer", "Arun Gupta"]
    assert ax.get_legend().get_texts()[0].get_text() == "Ramesh Iyer trend"
    plt.close(fig)

"""Load uploads (CSV / XLSX / DOCX / PDF / TXT) and write redacted versions back out."""
from __future__ import annotations

import io
from pathlib import Path

import pandas as pd

TABLE_EXT = {".csv", ".tsv", ".xlsx", ".xlsm", ".xls"}
TEXT_EXT = {".txt", ".md", ".json", ".log"}
DOC_EXT = {".docx", ".pdf"}


def kind_of(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in TABLE_EXT:
        return "table"
    if ext in TEXT_EXT:
        return "text"
    if ext in DOC_EXT:
        return ext[1:]
    return "unsupported"


def read_table(data: bytes, filename: str) -> pd.DataFrame:
    ext = Path(filename).suffix.lower()
    if ext in (".csv", ".tsv"):
        return pd.read_csv(io.BytesIO(data), sep="\t" if ext == ".tsv" else ",", keep_default_na=True,
                           dtype=_text_dtypes(data, ext))
    return pd.read_excel(io.BytesIO(data))


def _text_dtypes(data: bytes, ext: str):
    """Keep phone/aadhaar-like columns as strings (preserve +91 and leading zeros)."""
    head = pd.read_csv(io.BytesIO(data), sep="\t" if ext == ".tsv" else ",", nrows=50)
    import re

    out = {}
    for c in head.columns:
        if re.search(r"(?i)phone|mobile|aadh|account|a/c|card|pin|zip|contact|id", str(c)):
            out[c] = str
    return out


def read_text(data: bytes, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".docx":
        import docx

        d = docx.Document(io.BytesIO(data))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append("\t".join(c.text for c in row.cells))
        return "\n".join(parts)
    if ext == ".pdf":
        from pypdf import PdfReader

        r = PdfReader(io.BytesIO(data))
        return "\n\n".join((p.extract_text() or "") for p in r.pages)
    return data.decode("utf-8", errors="replace")


def write_table(df: pd.DataFrame, filename: str) -> bytes:
    ext = Path(filename).suffix.lower()
    buf = io.BytesIO()
    if ext in (".xlsx", ".xlsm", ".xls"):
        df.to_excel(buf, index=False)
    else:
        df.to_csv(buf, index=False, sep="\t" if ext == ".tsv" else ",")
    return buf.getvalue()


def redacted_name(filename: str) -> str:
    p = Path(filename)
    ext = p.suffix.lower()
    if ext in (".pdf", ".docx"):
        ext = ".txt"  # we re-emit documents as redacted plain text
    if ext == ".xls":
        ext = ".xlsx"
    return f"{p.stem}{ext}"

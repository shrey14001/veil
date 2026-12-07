"""Turn tokens back into real values: text, streams, JSON, DataFrames, files, charts.

Robust to the ways LLMs mangle tokens:
  PERSON_017, PERSON_17, person_017, PERSON-17, PERSON#17, PERSON\\_017 (markdown escape),
  "Person 17" / "PERSON 17" (space form, only for PERSON or ALL-CAPS to avoid "account 5 days").
Tokens that look real but are not in the vault (hallucinated) are left untouched and reported.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Callable

from .entities import RehydrationResult, TOKEN_TYPES, types_version

_tok: tuple[int, re.Pattern] | None = None


def token_re() -> re.Pattern:
    """Lenient token matcher for every known type (built-in + policy-defined)."""
    global _tok
    if _tok is None or _tok[0] != types_version():
        types = "|".join(TOKEN_TYPES)
        _tok = (types_version(), re.compile(rf"(?<![A-Za-z0-9])({types})(\\?[_\-#]|\s)0*(\d{{1,5}})(?![0-9])", re.I))
    return _tok[1]


TOKEN_RE = token_re()  # built-in types only; use token_re() to include policy-defined types
_PARTIAL_TAIL = re.compile(r"[A-Za-z]+(?:\\?[_\-# ]?\d*)?$")


class Rehydrator:
    def __init__(self, lookup: Callable[[str], str | None]):
        """lookup(token) -> real value or None. Usually Vault.value."""
        self.lookup = lookup

    def _canonical(self, type_: str, num: str) -> str:
        n = int(num)
        return f"{type_.upper()}_{n:03d}" if n < 1000 else f"{type_.upper()}_{n}"

    def text(self, s: str) -> RehydrationResult:
        if not isinstance(s, str) or not s:
            return RehydrationResult(s or "")
        unknown: list[str] = []
        variants: list[str] = []
        count = 0

        def sub(m: re.Match) -> str:
            nonlocal count
            type_, sep, num = m.group(1), m.group(2), m.group(3)
            if sep.isspace() and not (type_.isupper() or type_.lower() == "person"):
                return m.group()  # "account 5" in prose: not a token
            canon = self._canonical(type_, num)
            val = self.lookup(canon)
            if val is None:
                if not sep.isspace():
                    unknown.append(canon)
                return m.group()
            if m.group() != canon:
                variants.append(m.group())
            count += 1
            return val

        out = token_re().sub(sub, s)
        return RehydrationResult(out, count, sorted(set(unknown)), variants)

    def __call__(self, s: str) -> str:
        return self.text(s).text

    # --------------------------------------------------------------- structures
    def obj(self, o):
        """Recursively rehydrate strings inside dicts / lists / tuples."""
        if isinstance(o, str):
            return self(o)
        if isinstance(o, dict):
            return {k: self.obj(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return type(o)(self.obj(v) for v in o)
        return o

    def dataframe(self, df):
        out = df.copy()
        out.columns = [self(str(c)) for c in out.columns]
        import pandas as pd

        for c in out.columns:
            if pd.api.types.is_object_dtype(out[c]) or pd.api.types.is_string_dtype(out[c]):
                out[c] = out[c].map(lambda v: self(v) if isinstance(v, str) else v)
        if pd.api.types.is_object_dtype(out.index) or pd.api.types.is_string_dtype(out.index):
            out.index = [self(i) if isinstance(i, str) else i for i in out.index]
        return out

    # --------------------------------------------------------------- files
    def file_bytes(self, data: bytes, filename: str) -> bytes:
        ext = Path(filename).suffix.lower()
        if ext in (".csv", ".txt", ".md", ".json", ".html", ".tsv", ".xml", ".py", ".sql", ".svg"):
            return self(data.decode("utf-8", errors="replace")).encode()
        if ext in (".xlsx", ".xlsm"):
            import openpyxl

            wb = openpyxl.load_workbook(io.BytesIO(data))
            for ws in wb.worksheets:
                ws.title = self(ws.title)[:31]
                for row in ws.iter_rows():
                    for cell in row:
                        if isinstance(cell.value, str):
                            cell.value = self(cell.value)
            buf = io.BytesIO()
            wb.save(buf)
            return buf.getvalue()
        if ext == ".docx":
            import docx

            d = docx.Document(io.BytesIO(data))

            def fix_par(p):
                full = "".join(r.text for r in p.runs)
                new = self(full)
                if new != full and p.runs:
                    p.runs[0].text = new
                    for r in p.runs[1:]:
                        r.text = ""

            for p in d.paragraphs:
                fix_par(p)
            for t in d.tables:
                for row in t.rows:
                    for cell in row.cells:
                        for p in cell.paragraphs:
                            fix_par(p)
            buf = io.BytesIO()
            d.save(buf)
            return buf.getvalue()
        raise ValueError(f"cannot rehydrate {ext} files")

    def file(self, src: str | Path, dst: str | Path) -> Path:
        src, dst = Path(src), Path(dst)
        dst.write_bytes(self.file_bytes(src.read_bytes(), src.name))
        return dst

    # --------------------------------------------------------------- charts
    def figure(self, fig) -> None:
        """Rewrite every text artist of a matplotlib figure in place."""
        fig.canvas.draw()
        for t in fig.texts:
            t.set_text(self(t.get_text()))
        if getattr(fig, "_suptitle", None) is not None:
            fig._suptitle.set_text(self(fig._suptitle.get_text()))
        for ax in fig.axes:
            ax.set_title(self(ax.get_title()))
            ax.set_xlabel(self(ax.get_xlabel()))
            ax.set_ylabel(self(ax.get_ylabel()))
            for axis, getter, setter_ticks, setter_labels in (
                ("x", ax.get_xticklabels, ax.set_xticks, ax.set_xticklabels),
                ("y", ax.get_yticklabels, ax.set_yticks, ax.set_yticklabels),
            ):
                labels = [lbl.get_text() for lbl in getter()]
                if any(token_re().search(lbl) for lbl in labels):
                    ticks = ax.get_xticks() if axis == "x" else ax.get_yticks()
                    setter_ticks(ticks)
                    setter_labels([self(lbl) for lbl in labels])
            for t in ax.texts:
                t.set_text(self(t.get_text()))
            leg = ax.get_legend()
            if leg:
                for t in leg.get_texts():
                    t.set_text(self(t.get_text()))
                if leg.get_title():
                    leg.get_title().set_text(self(leg.get_title().get_text()))


class StreamRehydrator:
    """Re-hydrate a token stream chunk by chunk without splitting a token in half.

    Holds back a trailing fragment that could still grow into a token
    ("PERS", "PERSON_0", "Person 1") until the next chunk or flush().
    """

    def __init__(self, rehydrator: Rehydrator):
        self.r = rehydrator
        self.buf = ""

    def _could_be_token(self, frag: str) -> bool:
        letters = re.match(r"[A-Za-z]+", frag)
        if not letters:
            return False
        w = letters.group().upper()
        rest = frag[letters.end():]
        if not rest:
            return any(t.startswith(w) for t in TOKEN_TYPES)
        return w in TOKEN_TYPES

    def feed(self, chunk: str) -> str:
        self.buf += chunk
        m = _PARTIAL_TAIL.search(self.buf)
        if m and self._could_be_token(m.group()):
            safe, self.buf = self.buf[: m.start()], self.buf[m.start():]
        else:
            safe, self.buf = self.buf, ""
        return self.r(safe)

    def flush(self) -> str:
        out, self.buf = self.r(self.buf), ""
        return out


def tokens_in(s: str) -> list[str]:
    return sorted({f"{m.group(1).upper()}_{int(m.group(3)):03d}" for m in token_re().finditer(s or "")
                   if not m.group(2).isspace()})


def to_json_str(o) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)

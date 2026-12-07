"""Analysis-preserving redaction for tables.

Each column gets a plan:
  tokenise   direct identifiers (name, phone, email, Aadhaar, PAN, account, card, UPI, customer id, address)
  generalise quasi-identifiers whose exact value is rarely needed (DOB -> age band, age -> band, pincode -> 3-digit prefix)
  scan       free text (notes, complaints): per-cell detection + tokenisation
  keep       analytical fields (amounts, dates, city, region, status, product, counts)

Rows are processed strong-identifiers-first so that a variant spelling of a name
("R. Iyer") can be linked to the person who owns the same phone/email.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict, field
from datetime import date

import pandas as pd

from .entities import Entity
from .names import is_plausible_name
from .policy import Policy, resolve
from .recognizers import (
    EMAIL_RE, PAN_RE, UPI_RE, age_band, digits, normalize_phone, pincode_prefix, verhoeff_valid,
)
from .redactor import Redactor

# Column rules, header patterns, generalisation and k-anonymity settings come from the policy
# (veil/policies/default.yaml: `columns`, `not_person_headers`, `quasi_identifiers`, `generalise`, `k_anonymity`).


@dataclass
class ColumnPlan:
    column: str
    kind: str  # tokenise | generalise | scan | keep
    pii_type: str | None = None
    reason: str = ""
    output_column: str | None = None
    derived: list[str] = field(default_factory=list)


def _norm_header(h: str) -> str:
    return re.sub(r"[_\-.]+", " ", str(h)).strip().lower()


def _sample(series: pd.Series, n: int = 60) -> list[str]:
    vals = [str(v).strip() for v in series.dropna().tolist() if str(v).strip()]
    return vals[:n]


def _value_type(vals: list[str], policy: Policy | None = None) -> tuple[str | None, float]:
    """Guess a column's PII type from its values. Returns (type, fraction matching)."""
    pol = resolve(policy)
    if not vals:
        return None, 0.0
    cities = pol.dictionaries["cities"]
    tests = {
        "EMAIL": lambda v: bool(EMAIL_RE.fullmatch(v)),
        "UPI": lambda v: bool(UPI_RE.fullmatch(v)),
        "PAN": lambda v: bool(PAN_RE.fullmatch(v.upper())),
        "AADHAAR": lambda v: len(digits(v)) == 12 and verhoeff_valid(digits(v)) and not re.search(r"[A-Za-z]", v),
        "PHONE": lambda v: bool(normalize_phone(v)) and not re.search(r"[A-Za-z]", v),
        "PERSON": lambda v: is_plausible_name(v, pol) and 1 <= len(v.split()) <= 4 and v.split()[0][:1].isupper()
                            and v.lower() not in cities,
    }
    for rec in pol.custom_recognizers:  # organisation-specific identifiers from the policy
        tests.setdefault(rec.type, rec.fullmatch)
    tests = {t: fn for t, fn in tests.items() if pol.enabled(t)}
    best, frac = None, 0.0
    for t, fn in tests.items():
        f = sum(1 for v in vals if fn(v)) / len(vals)
        if f > frac:
            best, frac = t, f
    return best, frac


def profile(df: pd.DataFrame, policy: Policy | None = None) -> list[ColumnPlan]:
    pol = resolve(policy)
    plans: list[ColumnPlan] = []
    for col in df.columns:
        h = _norm_header(col)
        vals = _sample(df[col])
        vtype, vfrac = _value_type(vals, pol)
        plan: ColumnPlan | None = None
        for rule in pol.column_rules:
            if rule.pattern.search(h):
                t, kind = rule.type, rule.kind
                if t == "PERSON" and (pol.not_person_headers.search(h) or vtype not in ("PERSON", None)):
                    continue
                if t == "PERSON" and vfrac < 0.5 and vals:
                    continue
                if kind == "scan":
                    t = "TEXT"
                elif kind == "tokenise" and not pol.enabled(t):
                    plan = ColumnPlan(col, "keep-scan", None, f"header '{col}': policy keeps {t}")
                    break
                elif kind == "generalise" and t not in pol.generalise:
                    # not generalised by this policy: a DOB is still an identifier, age/pincode are kept
                    tok = t == "DOB" and pol.enabled("DOB")
                    plan = ColumnPlan(col, "tokenise" if tok else "keep", "DOB" if tok else None,
                                      f"header '{col}': policy has no generalisation for {t}")
                    break
                plan = ColumnPlan(col, kind, t, f"header '{col}'")
                break
        numeric = pd.api.types.is_numeric_dtype(df[col])
        if vtype == "PERSON" and pol.not_person_headers.search(h):
            vtype = None  # an organisation / product / category column: name-like values are not people
        if plan is None and vtype and vfrac >= 0.6 and not (numeric and vtype == "PERSON"):
            if vtype == "PERSON":
                uniq = df[col].nunique(dropna=True)
                if uniq <= 20 and uniq < 0.2 * max(len(df), 1):
                    vtype = None  # low-cardinality categorical (e.g. product names) - scan instead
            if vtype:
                plan = ColumnPlan(col, "tokenise", vtype, f"{int(vfrac * 100)}% of values look like {vtype}")
        if plan is None:
            if numeric or pd.api.types.is_datetime64_any_dtype(df[col]):
                plan = ColumnPlan(col, "keep", None, "numeric/date column")
            else:
                avg_len = sum(len(v) for v in vals) / max(len(vals), 1)
                uniq = df[col].nunique(dropna=True)
                if avg_len > 25 or (uniq > 0.5 * max(len(df), 1) and avg_len > 12):
                    plan = ColumnPlan(col, "scan", "TEXT", "free text")
                else:
                    plan = ColumnPlan(col, "keep", None, "categorical / analytical",
                                      )
                    plan.kind = "keep-scan"  # kept, but still scanned for stray PII
        plans.append(plan)
    return plans


def _age_from_dob(v) -> int | None:
    try:
        d = pd.to_datetime(v, dayfirst=not re.match(r"\s*\d{4}-", str(v)), errors="coerce")
    except Exception:
        return None
    if pd.isna(d):
        return None
    t = date.today()
    return t.year - d.year - ((t.month, t.day) < (d.month, d.day))


def _city_from_address(addr: str, cities) -> str | None:
    low = str(addr).lower()
    for c in sorted(cities, key=len, reverse=True):
        if re.search(rf"\b{re.escape(c)}\b", low):
            return c.title()
    return None


def redact_dataframe(df: pd.DataFrame, redactor: Redactor, plans: list[ColumnPlan] | None = None,
                     k_min: int | None = None, use_ner: bool = True) -> tuple[pd.DataFrame, dict]:
    pol = redactor.policy
    STRONG_TYPES = redactor.strong_types  # noqa: N806
    k_min = pol.k if k_min is None else k_min
    gen = pol.generalise
    plans = plans or profile(df, pol)
    by_col = {p.column: p for p in plans}
    out = pd.DataFrame(index=df.index)
    counts: dict[str, int] = {}
    uncertain: list[dict] = []
    has_city = any(re.search(r"\bcity\b", _norm_header(c)) for c in df.columns)

    def bump(t, n=1):
        counts[t] = counts.get(t, 0) + n

    order = sorted(plans, key=lambda p: (p.kind != "tokenise" or p.pii_type not in STRONG_TYPES,
                                         p.pii_type != "PERSON", p.kind != "tokenise", p.kind == "keep"))
    cell_cache: dict[tuple[str, str], tuple[str, list[Entity]]] = {}
    row_strong: dict = {i: [] for i in df.index}
    columns_out: dict[str, list] = {}

    for p in order:
        col = df[p.column]
        if p.kind == "tokenise":
            vals = []
            for i, v in col.items():
                if pd.isna(v) or str(v).strip() == "":
                    vals.append(v)
                    continue
                if p.pii_type == "ADDRESS":
                    tok = redactor.redact_value("ADDRESS", v)
                else:
                    tok = redactor.redact_value(p.pii_type, v, context_tokens=row_strong[i])
                    if p.pii_type in STRONG_TYPES:
                        row_strong[i].append(tok)
                    if p.pii_type == "PERSON":
                        redactor.note_row_links(row_strong[i], tok)
                vals.append(tok)
                bump(p.pii_type)
            columns_out[p.column] = vals
            if p.pii_type == "ADDRESS" and not has_city:
                name = f"{p.column}_city"
                columns_out[name] = [(_city_from_address(v, pol.dictionaries["cities"]) if isinstance(v, str) else None)
                                     for v in col]
                p.derived.append(name)
        elif p.kind == "generalise":
            g = gen.get(p.pii_type) or {}
            w, keep = int(g.get("width", 10)), int(g.get("keep", 3))
            if p.pii_type == "DOB":
                name = "age_band" if "age_band" not in df.columns else f"{p.column}_age_band"
                columns_out[name] = [age_band(_age_from_dob(v), w) if not pd.isna(v) else None for v in col]
                p.output_column, p.reason = name, f"date of birth -> {w}-year age band"
                bump("DOB", int(col.notna().sum()))
            elif p.pii_type == "AGE":
                columns_out[p.column] = [age_band(v, w) if not pd.isna(v) else None for v in col]
                p.reason = f"exact age -> {w}-year band"
            elif p.pii_type == "PIN":
                columns_out[p.column] = [pincode_prefix(v, keep) if not pd.isna(v) else None for v in col]
                p.reason = f"pincode -> first {keep} digits (sorting district)"
        elif p.kind in ("scan", "keep-scan"):
            if p.kind == "keep-scan" and (pd.api.types.is_numeric_dtype(col)):
                columns_out[p.column] = list(col)
                continue
            vals = []
            for i, v in col.items():
                if not isinstance(v, str) or not v.strip():
                    vals.append(v)
                    continue
                key = (p.column, v)
                if key in cell_cache and p.kind == "keep-scan":
                    red, ents = cell_cache[key]
                else:
                    res = redactor.redact_text(v, use_ner=use_ner and p.kind == "scan",
                                               context_tokens=row_strong[i])
                    red, ents = res.text, res.entities
                    cell_cache[key] = (red, ents)
                    for e in ents:
                        bump(e.type)
                        if e.uncertain:
                            uncertain.append({"row": int(i) if isinstance(i, (int,)) else str(i), "column": p.column,
                                              "type": e.type, "token": e.token, "confidence": e.confidence,
                                              "source": e.source, "value": e.text, "note": e.note})
                vals.append(red)
            columns_out[p.column] = vals
        else:
            columns_out[p.column] = list(col)

    # keep original column order, derived columns right after their source
    for c in df.columns:
        p = by_col[c]
        if p.output_column and p.output_column != c:
            out[p.output_column] = columns_out[p.output_column]
        elif c in columns_out:
            out[c] = columns_out[c]
        for d in p.derived:
            out[d] = columns_out[d]

    k_report = _k_anonymity(out, k_min, pol)
    report = {
        "rows": int(len(df)),
        "columns": [asdict(p) for p in plans],
        "entity_counts": counts,
        "uncertain": uncertain,
        "links": redactor.link_notes[-200:],
        "k_anonymity": k_report,
    }
    return out, report


def _k_anonymity(df: pd.DataFrame, k_min: int, policy: Policy | None = None) -> dict:
    """Measure (and if needed reduce) re-identification risk from kept quasi-identifiers."""
    pol = resolve(policy)
    qi = [c for c in df.columns if pol.quasi_identifiers.search(_norm_header(c))]
    if not qi:
        return {"quasi_identifiers": [], "min_k": None, "actions": []}
    actions: list[str] = []

    def min_k(cols):
        if not cols:
            return len(df)
        return int(df.groupby(cols, dropna=False).size().min())

    def widen(b):
        if not isinstance(b, str) or "-" not in b:
            return b
        lo = int(b.split("-")[0]) // 20 * 20
        return f"{lo}-{lo + 19}"

    k = min_k(qi)
    # Mitigation ladder (policy order), least analytical damage first, until every combination covers >= k_min.
    for step in pol.ladder:
        if k >= k_min:
            break
        if step == "suppress_pincode":
            for c in [c for c in qi if "pin" in c.lower() or "postal" in c.lower()]:
                if k >= k_min:
                    break
                df[c] = "suppressed"
                actions.append(f"suppressed '{c}' (min k was {k})")
                k = min_k(qi)
        elif step == "widen_age_band" and "age_band" in df.columns:
            df["age_band"] = df["age_band"].map(widen)
            actions.append(f"widened age_band to 20 years (min k was {k})")
            k = min_k(qi)
    sizes = df.groupby(qi, dropna=False).size()
    small = int((sizes < k_min).sum())
    return {"quasi_identifiers": qi, "min_k": k, "k_target": k_min, "small_groups": small, "actions": actions}

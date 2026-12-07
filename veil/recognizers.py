"""Recognizers: find PII spans in free text.

Architecture (same shape as Presidio / Phileas filters):

    Recognizer             one PII type; returns Entities with a confidence
      └─ PatternRecognizer  declarative: patterns [(regex, confidence)], context terms, a named
                            validator (veil.validators), priority. Policy files create these.
         ├─ AadhaarRecognizer / CardRecognizer / PhoneRecognizer / AddressRecognizer
         │                  built-ins that need scoring logic beyond "pattern + checksum + context"
         └─ (Email, UPI, PAN, Account, IP, DOB are plain PatternRecognizers)
    DictionaryRecognizer   a list of terms (exact or fuzzy), e.g. project code names, VIP names

Which recognizers run, and what happens to each type, is decided by the policy
(veil/policy.py, veil/policies/default.yaml), not by this module.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import regex as re2  # supports match timeouts: used for patterns that come from policy files

from .entities import Entity
from .validators import (  # noqa: F401  (re-exported for backwards compatibility)
    digits, get_validator, luhn_valid, verhoeff_check_digit, verhoeff_valid,
)

log = logging.getLogger("veil.recognizers")


# =========================================================================== normalisers
def normalize_phone(value: str) -> str | None:
    """Canonical key for a phone number, or None if it is not a plausible phone."""
    raw = value.strip()
    d = digits(raw)
    intl = raw.startswith("+") or raw.startswith("00")
    if raw.startswith("00"):
        d = d[2:]
    if len(d) == 12 and d.startswith("91") and d[2] in "6789":
        return d[2:]
    if len(d) == 11 and d.startswith("0"):
        return d[1:] if d[1] in "6789" else d  # mobile with trunk 0, or landline
    if len(d) == 10 and d[0] in "6789" and not intl:
        return d
    if intl and 8 <= len(d) <= 15:
        return "+" + d
    return None


HONORIFICS = r"(?:mr|mrs|ms|miss|dr|shri|sri|smt|kumari|prof|mx)"
_HON_RE = re.compile(rf"^\s*{HONORIFICS}\.?\s+", re.I)


def normalize_name(name: str) -> str:
    # Drop the honorific before reordering, or "Mrs. Iyer, Ramesh" would become "Ramesh Mrs. Iyer".
    n = _HON_RE.sub("", str(name).strip())
    if "," in n:  # "Iyer, Ramesh" -> "Ramesh Iyer"
        parts = [p.strip() for p in n.split(",", 1)]
        if all(parts):
            n = f"{parts[1]} {parts[0]}"
    n = _HON_RE.sub("", n)  # "Iyer, Dr. Ramesh": the honorific was after the comma
    n = re.sub(r"[.’']", " ", n)
    n = re.sub(r"\s+", " ", n).strip().lower()
    return n


# Named normalisers; policy-defined types pick one with `normalize: digits` etc.
NORMALIZERS = {
    "digits": digits,
    "lower": lambda v: v.lower(),
    "upper": lambda v: v.upper(),
    "compact_upper": lambda v: re.sub(r"[\s-]", "", v).upper(),
    "name": normalize_name,
    "phone": lambda v: normalize_phone(v) or digits(v),
    "text": lambda v: re.sub(r"\s+", " ", v).strip().lower(),
}
TYPE_NORMALIZER: dict[str, str] = {
    "PHONE": "phone", "AADHAAR": "digits", "ACCOUNT": "digits", "CARD": "digits",
    "EMAIL": "lower", "UPI": "lower", "PAN": "compact_upper", "CUSTID": "compact_upper", "PERSON": "name",
}


def normalize(type_: str, value: str) -> str:
    """Canonical lookup key used for consistent tokenisation (same value -> same token)."""
    v = str(value).strip()
    return NORMALIZERS[TYPE_NORMALIZER.get(type_, "text")](v)


# =========================================================================== patterns
CONTEXT = {
    "PHONE": re.compile(r"(?i)\b(?:ph(?:one)?|mob(?:ile)?|cell|call(?:ed)?|contact|whats ?app|tel|reach)\b"),
    "AADHAAR": re.compile(r"(?i)\b(?:aadh?aa?r|uid(?:ai)?)\b"),
    "ACCOUNT": re.compile(r"(?i)\b(?:a/?c|acct|account|loan)\b"),
    "CARD": re.compile(r"(?i)\b(?:card|visa|master ?card|rupay|amex)\b"),
}

EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w-])")
UPI_RE = re.compile(
    r"(?<![\w.+-])[A-Za-z0-9._-]{2,}@(?:ok)?(?:axis|ybl|paytm|sbi|hdfcbank|icici|ibl|axl|upi|apl|kotak|yesbank|idfcbank)\b(?!\.[A-Za-z])",
    re.I,
)
PHONE_RE = re.compile(r"(?<![\w+])(?:(?:\+|00)\d{1,3}[\s.-]?)?\(?\d{2,5}\)?(?:[\s.-]?\d{2,5}){1,4}(?![\w])")
AADHAAR_RE = re.compile(r"(?<![\d])[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}(?![\d])")
PAN_RE = re.compile(r"\b[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z]\b")
CARD_RE = re.compile(r"(?<![\d])(?:\d[ -]?){12,18}\d(?![\d])")
ACCOUNT_RE = re.compile(
    r"(?i)\b(?:a/?c|acct|account|loan a/?c)(?:\s*(?:no\.?|number|#))?\s*[:\-]?\s*((?:[A-Z]{2,4}[-/])?\d[\d -]{6,20}\d)"
)
IP_RE = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
DOB_RE = re.compile(
    r"(?i)\b(?:dob|d\.o\.b\.?|date of birth|born(?: on)?)\s*[:\-]?\s*(\d{1,2}[/\-. ]\d{1,2}[/\-. ]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2} [A-Za-z]{3,9},? \d{4})"
)
ADDRESS_RE = re.compile(
    r"(?i)\b(?:(?:flat|house|h\.? ?no\.?|plot|door|apt|#)\s*(?:no\.?\s*)?[\w/-]+,?\s*)?"
    r"\d{1,5}[A-Za-z]?(?:[/-]\d+)?,?\s+"
    r"(?:[A-Za-z0-9.']+\s+){0,5}?"
    r"(?:road|rd|street|st|nagar|lane|marg|layout|colony|sector|block|cross|main|avenue|apartments?|society|enclave|vihar|puram|halli|bagh|chowk|gali|phase)\b"
    r"(?:[,\s]+[A-Za-z0-9.'-]+){0,6}?"
    r"(?:[,\s-]+\d{3}\s?\d{3}\b|(?=[.;\n)]|$))"
)
PIN_IN_TEXT = re.compile(r"\b[1-9]\d{2}\s?\d{3}\b")


def _near(text: str, start: int, end: int, type_: str, window: int = 30) -> bool:
    pat = CONTEXT.get(type_)
    if not pat:
        return False
    return bool(pat.search(text[max(0, start - window): min(len(text), end + 10)]))


# =========================================================================== recognizer classes
@dataclass
class PatternSpec:
    regex: str
    confidence: float
    group: int = 0


class Recognizer:
    """Base class. Subclasses implement analyze(); `fullmatch` is used for column profiling."""

    type: str = ""
    priority: int = 0
    source: str = "regex"
    name: str = ""

    def analyze(self, text: str) -> list[Entity]:
        raise NotImplementedError

    def fullmatch(self, value: str) -> bool:
        """Does a whole cell look like this type? Used to profile spreadsheet columns."""
        ents = self.analyze(value)
        return any(e.start == 0 and e.end == len(value.strip()) for e in ents)

    def describe(self) -> dict:
        return {"name": self.name or type(self).__name__, "type": self.type, "priority": self.priority,
                "source": self.source}


class PatternRecognizer(Recognizer):
    """Declarative recognizer: patterns + optional context terms + optional named validator.

    Scoring, per match:
      validator passes (or none)  -> pattern confidence, raised to `context_confidence` if context is near
      validator fails             -> dropped, unless context is near and `invalid_with_context` is set
      require_context and none    -> dropped
    """

    def __init__(self, type_: str, patterns: list[PatternSpec], *, context: list[str] | None = None,
                 context_regex: str | re.Pattern | None = None, context_window: tuple[int, int] = (30, 10),
                 context_confidence: float | None = None, validator: str | None = None,
                 invalid_with_context: float | None = None, require_context: bool = False, priority: int = 0,
                 source: str = "regex", name: str = "", timeout_ms: int | None = None, flags: int = 0):
        self.type, self.priority, self.source, self.name = type_, priority, source, name or type_.lower()
        self.timeout = timeout_ms / 1000 if timeout_ms else None
        lib = re2 if self.timeout else re  # untrusted (policy) patterns run under a timeout
        self.patterns = [(p.regex if isinstance(p.regex, (re.Pattern, re2.Pattern)) else lib.compile(p.regex, flags),
                          p.confidence, p.group) for p in patterns]
        if context_regex is not None:
            self.context = context_regex if isinstance(context_regex, re.Pattern) else re.compile(context_regex)
        elif context:
            self.context = re.compile(r"(?i)\b(?:" + "|".join(re.escape(t) for t in context) + r")\b")
        else:
            self.context = None
        self.context_window = context_window
        self.context_confidence = context_confidence
        self.validator_name = validator
        self.validator = get_validator(validator)
        self.invalid_with_context = invalid_with_context
        self.require_context = require_context

    def near(self, text: str, start: int, end: int) -> bool:
        if self.context is None:
            return False
        before, after = self.context_window
        return bool(self.context.search(text[max(0, start - before): min(len(text), end + after)]))

    def _finditer(self, pat, text):
        if self.timeout:
            try:
                return list(pat.finditer(text, timeout=self.timeout))
            except TimeoutError:
                log.warning("pattern for %s timed out after %.0f ms; skipped for this text", self.type,
                            self.timeout * 1000)
                return []
        return pat.finditer(text)

    def score(self, value: str, conf: float, text: str, start: int, end: int) -> tuple[float | None, str | None]:
        ctx = self.near(text, start, end)
        if self.require_context and not ctx:
            return None, None
        if self.validator and not self.validator(value):
            if ctx and self.invalid_with_context is not None:
                return self.invalid_with_context, f"{self.validator_name} check failed"
            return None, None
        if ctx and self.context_confidence is not None:
            conf = max(conf, self.context_confidence)
        return conf, None

    def analyze(self, text: str) -> list[Entity]:
        out: list[Entity] = []
        for pat, conf, group in self.patterns:
            for m in self._finditer(pat, text):
                start, end, value = m.start(group), m.end(group), m.group(group)
                c, note = self.score(value, conf, text, start, end)
                if c is not None:
                    out.append(Entity(self.type, start, end, value, c, self.source, note=note,
                                      priority=self.priority))
        return out

    def describe(self) -> dict:
        d = super().describe()
        d.update({"patterns": [(p.pattern, c) for p, c, _ in self.patterns], "validator": self.validator_name,
                  "context": self.context.pattern if self.context else None})
        return d


class AadhaarRecognizer(PatternRecognizer):
    """12 digits, first 2-9. Verhoeff + context + 4-4-4 formatting decide the confidence."""

    def __init__(self):
        super().__init__("AADHAAR", [PatternSpec(AADHAAR_RE, 0.85)], context_regex=CONTEXT["AADHAAR"],
                         validator="verhoeff", name="aadhaar")

    def score(self, value, conf, text, start, end):
        ok = verhoeff_valid(digits(value))
        ctx = self.near(text, start, end)
        if not (ok or ctx):
            return None, None
        formatted = bool(re.fullmatch(r"\d{4}[\s-]\d{4}[\s-]\d{4}", value))
        c = 0.97 if (ok and (ctx or formatted)) else (0.85 if ok else 0.7)
        return c, None if ok else "checksum failed"


class CardRecognizer(PatternRecognizer):
    """13-19 digits, issuer prefix 3/4/5/6, Luhn checksum."""

    def __init__(self):
        super().__init__("CARD", [PatternSpec(CARD_RE, 0.85)], context_regex=CONTEXT["CARD"],
                         context_confidence=0.95, validator="luhn", name="card")

    def score(self, value, conf, text, start, end):
        d = digits(value)
        if not (13 <= len(d) <= 19 and d[0] in "3456"):
            return None, None
        return super().score(value, conf, text, start, end)


class PhoneRecognizer(PatternRecognizer):
    """Any Indian format; confidence from mobile vs landline vs international and context words."""

    def __init__(self):
        super().__init__("PHONE", [PatternSpec(PHONE_RE, 0.86)], context_regex=CONTEXT["PHONE"], name="phone")

    def analyze(self, text):
        out = []
        for m in PHONE_RE.finditer(text):
            g, start = m.group(), m.start()
            if g.startswith("(") and ")" not in g:  # "(98201 44321)": the bracket wraps the number, it isn't an area code
                g, start = g[1:], start + 1
            g = g.strip()
            key = normalize_phone(g)
            if not key:
                continue
            ctx = self.near(text, start, start + len(g))
            if key.startswith("+"):
                conf = 0.9
            elif len(key) == 10 and key[0] in "6789":
                conf = 0.95 if ctx else 0.86
            else:  # landline
                conf = 0.85 if ctx else 0.65
            out.append(Entity("PHONE", start, start + len(g), g, conf, "regex", priority=self.priority))
        return out


class AddressRecognizer(PatternRecognizer):
    """House number + road/nagar/layout… ; a pincode raises confidence."""

    def __init__(self):
        super().__init__("ADDRESS", [PatternSpec(ADDRESS_RE, 0.7)], name="address")

    def analyze(self, text):
        out = []
        for m in ADDRESS_RE.finditer(text):
            span = m.group().strip(" ,")
            if len(span) < 12:
                continue
            start = m.start() + m.group().find(span)
            conf = 0.85 if PIN_IN_TEXT.search(span) else 0.7
            out.append(Entity("ADDRESS", start, start + len(span), span, conf, "regex", priority=self.priority))
        return out


class DictionaryRecognizer(Recognizer):
    """Terms from a list (policy `terms:` or a file). Exact (case-insensitive) or fuzzy (rapidfuzz ratio)."""

    def __init__(self, type_: str, terms: list[str], confidence: float = 0.9, fuzzy: int | None = None,
                 priority: int = 0, name: str = ""):
        self.type, self.priority, self.source, self.name = type_, priority, "dictionary", name or f"{type_.lower()}-dict"
        self.terms = sorted({t.strip() for t in terms if t.strip()}, key=len, reverse=True)
        self.confidence, self.fuzzy = confidence, fuzzy
        self._exact = re.compile(r"(?<![\w])(?:" + "|".join(map(re.escape, self.terms)) + r")(?![\w])", re.I) \
            if self.terms else None
        self._lens = sorted({len(t.split()) for t in self.terms})
        self._canon = {t.lower(): t for t in self.terms}

    def analyze(self, text):
        out: list[Entity] = []
        if not self._exact:
            return out
        taken = []
        for m in self._exact.finditer(text):
            out.append(Entity(self.type, m.start(), m.end(), m.group(), self.confidence, self.source,
                              priority=self.priority, canonical=self._canon.get(m.group().lower())))
            taken.append((m.start(), m.end()))
        if self.fuzzy:
            from rapidfuzz import fuzz, process

            words = list(re.finditer(r"[\w'.-]+", text))
            for n in self._lens:
                for i in range(len(words) - n + 1):
                    s, e = words[i].start(), words[i + n - 1].end()
                    if any(s < b and a < e for a, b in taken):
                        continue
                    cand = text[s:e]
                    hit = process.extractOne(cand.lower(), list(self._canon), scorer=fuzz.ratio,
                                             score_cutoff=self.fuzzy)
                    if hit:
                        out.append(Entity(self.type, s, e, cand, round(self.confidence * hit[1] / 100, 2),
                                          self.source, note=f"fuzzy match ({hit[1]:.0f})", priority=self.priority,
                                          canonical=self._canon[hit[0]]))
                        taken.append((s, e))
        return out

    def describe(self):
        d = super().describe()
        d.update({"terms": len(self.terms), "fuzzy": self.fuzzy})
        return d


def builtin_recognizers() -> list[Recognizer]:
    """The built-in recognizer set, in evaluation order."""
    return [
        PatternRecognizer("EMAIL", [PatternSpec(EMAIL_RE, 0.99)], name="email"),
        PatternRecognizer("UPI", [PatternSpec(UPI_RE, 0.95)], name="upi"),
        PatternRecognizer("PAN", [PatternSpec(PAN_RE, 0.95)], validator="pan_structure", name="pan"),
        AadhaarRecognizer(),
        CardRecognizer(),
        PatternRecognizer("ACCOUNT", [PatternSpec(ACCOUNT_RE, 0.9, group=1)], name="account"),
        PhoneRecognizer(),
        PatternRecognizer("IPADDR", [PatternSpec(IP_RE, 0.9)], name="ip"),
        PatternRecognizer("DOB", [PatternSpec(DOB_RE, 0.9, group=1)], name="dob"),
        AddressRecognizer(),
    ]


def find_patterns(text: str, policy=None) -> list[Entity]:
    """Run every recognizer the policy enables over free text."""
    from .policy import get_policy

    out: list[Entity] = []
    for rec in (policy or get_policy()).recognizers:
        out.extend(rec.analyze(text))
    return out


# =========================================================================== generalisers
def age_band(age, width: int = 10) -> str | None:
    try:
        a = int(float(age))
    except (TypeError, ValueError):
        return None
    lo = (a // width) * width
    return f"{lo}-{lo + width - 1}"


def pincode_prefix(pin, keep: int = 3) -> str | None:
    d = digits(str(pin))
    if len(d) != 6:
        return None
    return d[:keep] + "x" * (6 - keep)

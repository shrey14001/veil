"""The redaction engine: detect -> resolve -> tokenise, consistently across a dataset."""
from __future__ import annotations

import re

from .entities import TOKEN_TYPES, Entity, RedactionResult, types_version
from .names import compatible, detect_people, is_plausible_name, variants
from .policy import Policy, resolve
from .recognizers import find_patterns, normalize, normalize_name
from .vault import Vault

# Default strong identifiers (the policy's `strong_types` is what a Redactor actually uses).
STRONG_TYPES = {"PHONE", "EMAIL", "AADHAAR", "PAN", "ACCOUNT", "CARD", "UPI", "CUSTID"}
_strict: tuple[int, re.Pattern] | None = None


def strict_token_re() -> re.Pattern:
    """Exact token shape (PERSON_017) for every known type, including policy-defined ones."""
    global _strict
    if _strict is None or _strict[0] != types_version():
        _strict = (types_version(), re.compile(r"\b(?:" + "|".join(TOKEN_TYPES) + r")_\d{3,5}\b"))
    return _strict[1]


class Redactor:
    def __init__(self, vault: Vault, use_ner: bool = True, policy: Policy | str | dict | None = None):
        self.vault = vault
        self.use_ner = use_ner
        self.policy = resolve(policy)
        self.strong_types = set(self.policy.strong_types)
        self.strong_to_person: dict[str, str] = {}  # e.g. PHONE_004 -> PERSON_017 (record linkage)
        self.link_notes: list[dict] = []  # audit trail of variant-linking decisions (tokens only)
        self.user_values: dict[str, str] = {}  # extra values the user asked to always redact -> type
        self.allow_values: set[str] = set()  # values the user marked as "not PII"
        self._mver = -1
        self._ci_re: re.Pattern | None = None
        self._cs_re: re.Pattern | None = None
        self._alias_map: dict[str, str] = {}

    # ------------------------------------------------------------------ registration
    def _persons(self):
        for token, type_, value, _ in self.vault.items():
            if type_ == "PERSON":
                yield token, normalize_name(value)

    def register(self, type_: str, value: str, context_tokens=(), confidence: float = 1.0) -> str:
        """Return the token for a value, creating or linking as needed."""
        value = str(value).strip()
        norm = normalize(type_, value)
        tok = self.vault.lookup(type_, norm)
        if tok:
            self.vault.add_alias(tok, type_, norm, value)
            return tok
        if type_ == "PERSON":
            tok = self._link_person(norm, value, context_tokens)
            if tok:
                self.vault.add_alias(tok, type_, norm, value)
                return tok
        return self.vault.create(type_, value, norm)

    def _link_person(self, norm: str, raw: str, context_tokens) -> str | None:
        # 1) Record linkage: the same phone/email/id already belongs to a compatible person.
        for ct in context_tokens:
            p = self.strong_to_person.get(ct)
            if p:
                pv = self.vault.value(p)
                if pv and compatible(norm, normalize_name(pv)) >= 0.8:
                    self.link_notes.append({"token": p, "reason": f"shares {ct.split('_')[0]} with existing record"})
                    return p
        # 2) Unique compatible variant among known people ("R. Iyer" -> "Ramesh Iyer").
        cands = [(t, s) for t, pn in self._persons() if (s := compatible(norm, pn)) > 0]
        if len(cands) == 1:
            t, s = cands[0]
            self.link_notes.append({"token": t, "reason": f"unique name variant (score {s:.2f})"})
            return t
        if len(cands) > 1:
            self.link_notes.append(
                {"token": None, "reason": f"ambiguous variant matched {len(cands)} people; kept separate",
                 "candidates": [t for t, _ in cands]}
            )
        return None

    def note_row_links(self, strong_tokens, person_token: str) -> None:
        for t in strong_tokens:
            self.strong_to_person.setdefault(t, person_token)

    def add_user_value(self, value: str, type_: str = "PERSON") -> None:
        self.user_values[value] = type_
        self._mver = -1

    def allow(self, value: str) -> None:
        self.allow_values.add(value.strip().lower())

    # ------------------------------------------------------------------ known-value matcher
    def _build_matcher(self) -> None:
        if self._mver == self.vault.version:
            return
        ci: dict[str, str] = {}
        first_names: dict[str, set[str]] = {}
        variant_owner: dict[str, set[str]] = {}
        for token, type_, value, aliases in self.vault.items():
            if type_ in ("PHONE", "AADHAAR", "ACCOUNT", "CARD"):
                continue  # matched via regex + normalisation instead
            for a in aliases:
                a = a.strip()
                if len(a) >= 3:
                    ci[a.lower()] = token
            if type_ == "PERSON":
                for v in variants(value):
                    variant_owner.setdefault(v.lower(), set()).add(token)
                parts = value.split()
                if len(parts) >= 2:
                    first_names.setdefault(parts[0], set()).add(token)
        for v, owners in variant_owner.items():
            if v in ci:
                continue
            # unique variant -> that person; ambiguous ("P. Nair" for Priya/Prakash) -> still redacted,
            # but gets its own token instead of being merged with either person
            ci[v] = next(iter(owners)) if len(owners) == 1 else "__user__:PERSON"
        for v, t in self.user_values.items():
            ci.setdefault(v.lower(), f"__user__:{t}")
        cs = {f: next(iter(ts)) for f, ts in first_names.items()
              if len(ts) == 1 and len(f) >= 4 and f.lower() not in self.policy.dictionaries["stopwords"] and f[0].isupper()}
        self._alias_map = ci | {k: v for k, v in cs.items()}
        alts = sorted(ci, key=len, reverse=True)
        self._ci_re = re.compile(r"(?<![\w@.])(?:" + "|".join(map(re.escape, alts)) + r")(?![\w@])", re.I) if alts else None
        cs_alts = sorted(cs, key=len, reverse=True)
        self._cs_re = re.compile(r"(?<![\w@.])(?:" + "|".join(map(re.escape, cs_alts)) + r")(?![\w@])") if cs_alts else None
        self._cs_map = cs
        self._mver = self.vault.version

    def _known(self, text: str) -> list[Entity]:
        self._build_matcher()
        out: list[Entity] = []
        if self._ci_re:
            for m in self._ci_re.finditer(text):
                tok = self._alias_map.get(m.group().lower())
                if not tok:
                    continue
                if tok.startswith("__user__:"):
                    out.append(Entity(tok.split(":", 1)[1], m.start(), m.end(), m.group(), 0.99, "user"))
                else:
                    out.append(Entity(self.vault.type_of(tok) or "PERSON", m.start(), m.end(), m.group(), 0.99,
                                      "known", token=tok))
        if self._cs_re:
            for m in self._cs_re.finditer(text):
                tok = self._cs_map[m.group()]
                out.append(Entity("PERSON", m.start(), m.end(), m.group(), 0.85, "known", token=tok,
                                  note="first name of a known person"))
        return out

    # ------------------------------------------------------------------ free text
    def detect(self, text: str, use_ner: bool | None = None) -> list[Entity]:
        use_ner = self.use_ner if use_ner is None else use_ner
        pol = self.policy
        protected = [(m.start(), m.end()) for m in strict_token_re().finditer(text)]
        cands = self._known(text) + find_patterns(text, pol) + detect_people(text, use_ner=use_ner, policy=pol)
        cands = [c for c in cands if c.text.strip().lower() not in self.allow_values and not pol.is_ignored(c.text)
                 and (c.source in ("known", "user") or pol.enabled(c.type))]
        # A name inside a longer name is part of it: "Rohan" (a known customer's first name) must not win over
        # "Rohan Sharma" and leave "Sharma" in the clear. The longer span is registered and linked on its merits.
        # Overlapping name spans are one name: "Priya Nair" (known) and "Nair Sharma" (NER) -> "Priya Nair Sharma".
        # Without merging, one of them wins and the rest of the name is sent in the clear.
        cands = self._merge_people(text, cands)
        people = [c for c in cands if c.type == "PERSON"]
        cands = [c for c in cands if not (c.type == "PERSON" and any(
            p is not c and p.start <= c.start and c.end <= p.end and (p.end - p.start) > (c.end - c.start)
            for p in people))]
        # Prefer: higher confidence, then policy priority, then longer span, then known-value matches.
        cands.sort(key=lambda e: (-e.confidence, -e.priority, -(e.end - e.start), e.source != "known"))
        taken: list[tuple[int, int]] = list(protected)
        chosen: list[Entity] = []
        for e in cands:
            if any(e.start < b and a < e.end for a, b in taken):
                continue
            taken.append((e.start, e.end))
            e.threshold = pol.review_threshold
            chosen.append(e)
        chosen.sort(key=lambda e: e.start)
        return chosen

    @staticmethod
    def _merge_people(text: str, cands: list[Entity]) -> list[Entity]:
        people = sorted((c for c in cands if c.type == "PERSON"), key=lambda c: c.start)
        merged: list[Entity] = []
        for c in people:
            last = merged[-1] if merged else None
            if last and c.start < last.end and c.end > last.end:  # overlap that extends the name
                start, end = last.start, c.end
                merged[-1] = Entity("PERSON", start, end, text[start:end], max(last.confidence, c.confidence),
                                    "heuristic", note="merged overlapping name spans")
            else:
                merged.append(c)
        extra = [m for m in merged if m not in people]
        return cands + extra

    def redact_text(self, text: str, use_ner: bool | None = None, context_tokens=()) -> RedactionResult:
        if not text or not isinstance(text, str):
            return RedactionResult(text or "", [])
        ents = self.detect(text, use_ner)
        strong: list[str] = list(context_tokens)
        for e in ents:  # strong identifiers first so names can link to them
            if e.type != "PERSON" and e.token is None:
                e.token = self.register(e.type, e.canonical or e.text, confidence=e.confidence)
                if e.canonical and normalize(e.type, e.canonical) != normalize(e.type, e.text):
                    # near-miss spelling joins the canonical value's token and becomes a guard alias
                    self.vault.add_alias(e.token, e.type, normalize(e.type, e.text), e.text)
            if e.type in self.strong_types and e.token:
                strong.append(e.token)
        for e in ents:
            if e.type == "PERSON" and e.token is None:
                e.token = self.register("PERSON", e.text, context_tokens=strong, confidence=e.confidence)
        out = text
        for e in sorted(ents, key=lambda e: e.start, reverse=True):
            out = out[: e.start] + e.token + out[e.end:]
        return RedactionResult(out, ents)

    def redact_value(self, type_: str, value, context_tokens=()) -> str:
        """Tokenise a whole structured cell of a known type."""
        if value is None or (isinstance(value, float) and value != value) or str(value).strip() == "":
            return value
        s = str(value).strip()
        if type_ == "PERSON" and not is_plausible_name(s, self.policy) and not re.search(r"[A-Za-z]", s):
            return value
        return self.register(type_, s, context_tokens=context_tokens)

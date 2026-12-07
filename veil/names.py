"""Person-name detection in free text and name-variant matching."""
from __future__ import annotations

import re
from functools import lru_cache

from rapidfuzz import fuzz
from rapidfuzz.distance import OSA

from .entities import Entity
from .recognizers import HONORIFICS, normalize_name

_DICT_ATTRS = {"INDIAN_CITIES": "cities", "INDIAN_STATES": "states", "STOPWORDS": "stopwords",
               "FIRST_NAMES": "first_names"}


def __getattr__(attr):  # backwards compatibility: names.INDIAN_CITIES etc. come from the policy's dictionaries
    if attr in _DICT_ATTRS:
        from .policy import get_policy

        return get_policy().dictionaries[_DICT_ATTRS[attr]]
    raise AttributeError(attr)


def _dicts(policy):
    from .policy import resolve

    return resolve(policy).dictionaries


def _backend(policy):
    from .ner import get_backend
    from .policy import resolve

    return get_backend(resolve(policy).ner)


def ner_available(policy=None) -> bool:
    return _backend(policy).available


# A trailing company word makes it an organisation, not a person ("Anand Ltd", "Ganesh Group").
ORG_SUFFIXES = {
    "ltd", "limited", "pvt", "private", "llp", "llc", "inc", "incorporated", "corp", "corporation", "co", "company",
    "group", "holdings", "industries", "enterprises", "traders", "trading", "associates", "partners", "solutions",
    "technologies", "tech", "systems", "services", "consultants", "consulting", "ventures", "exports", "imports",
    "logistics", "labs", "plc", "gmbh", "foundation", "trust", "bank", "finance", "capital", "infra", "motors",
}


def is_plausible_name(s: str, policy=None) -> bool:
    s = s.strip()
    tail = re.split(r"[\s,&-]+", s.rstrip(". ").lower())
    if len(tail) >= 2 and tail[-1] in ORG_SUFFIXES:
        return False
    if not s or any(ch.isdigit() for ch in s) or len(s) < 3 or len(s) > 60:
        return False
    d = _dicts(policy)
    stop = d["stopwords"]
    low = normalize_name(s)
    if low in d["cities"] or low in d["states"]:
        return False
    words = low.split()
    if not words or all(w in stop for w in words):
        return False
    if any(w in stop for w in words) and len(words) == 1:
        return False
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z.' -]*", s))


_HON_NAME = re.compile(
    rf"\b((?i:{HONORIFICS}))\.?\s+([A-Z][a-z]+(?:\s+[A-Z](?:\.|(?![A-Za-z'])))?(?:\s+(?:[DO]')?[A-Z][a-z']+){{0,2}})\b"
)
_CUE_NAME = re.compile(
    r"\b(?:spoke (?:to|with)|talked to|called|met|per|wife|husband|son|daughter|brother|sister|father|mother|"
    r"nominee|guarantor|co-?applicant|contacted|assigned to|handled by|referred by|ref by|visited|told|informed|"
    r"cc|attn|from|by)\s+((?:[A-Z]\.\s?|[A-Z][a-z]{2,}\s+(?:[A-Z]\.?\s+)?)?[A-Z][a-z]{2,})\b"
)


# Given name + surname, optionally a middle name ("Priya Nair Sharma"); the third word stays on the same line.
_GAZ_NAME = re.compile(r"\b([A-Z][a-z]{2,})(?:\s+[A-Z]\.)?\s+(?:D'|O')?[A-Z][a-z']{1,}(?:[ \t]+(?:D'|O')?[A-Z][a-z']{1,})?\b")


def detect_people(text: str, use_ner: bool = True, policy=None) -> list[Entity]:
    """Person names in free text: honorifics, context cues, the given-name dictionary, then the NER backend."""
    from .policy import resolve

    pol = resolve(policy)
    if not pol.enabled("PERSON"):
        return []
    first_names = pol.dictionaries["first_names"]
    plausible = lambda s: is_plausible_name(s, pol)  # noqa: E731
    out: list[Entity] = []
    for m in _HON_NAME.finditer(text):
        if plausible(m.group(2)):
            out.append(Entity("PERSON", m.start(2), m.end(2), m.group(2), 0.9, "heuristic", note="honorific"))
    for m in _CUE_NAME.finditer(text):
        if plausible(m.group(1)):
            out.append(Entity("PERSON", m.start(1), m.end(1), m.group(1), 0.7, "heuristic", note="context cue"))
    d = pol.dictionaries
    pos = 0
    while (m := _GAZ_NAME.search(text, pos)):
        if m.group(1).lower() not in first_names:
            pos = m.end(1)  # "Dear Priya Nair": retry from "Priya", don't skip past it
            continue
        pos = m.end()
        span = m.group()
        words = span.split()
        if len(words) == 3 and (words[2].lower() in d["stopwords"] or words[2].lower() in d["cities"]
                                or words[2].lower() in d["states"] or words[2].lower() in ORG_SUFFIXES):
            span = span[: span.rstrip().rfind(" ")].rstrip()  # "Ramesh Iyer Mumbai" -> "Ramesh Iyer"
        if plausible(span):
            out.append(Entity("PERSON", m.start(), m.start() + len(span), span, 0.82, "heuristic", note="given-name gazetteer"))
    if use_ner:
        for start, end, span, score in _backend(pol).people(text):
            # strip trailing possessive / honorific prefix
            span2 = re.sub(r"(?:'s|’s)$", "", span)
            hon = re.match(rf"{HONORIFICS}\.?\s+", span2, re.I)
            if hon:
                start += hon.end()
                span2 = span2[hon.end():]
            if not plausible(span2) or not span2[:1].isupper():
                continue
            if score is None:  # model without scores (spaCy): calibrated by shape
                conf = 0.75 if " " in span2.strip() else 0.62
            else:  # scored model (GLiNER): its score, capped below rule-based certainty
                conf = round(min(score, 0.9), 2)
            out.append(Entity("PERSON", start, start + len(span2), span2, conf, "ner"))
    return out


# --------------------------------------------------------------------------- variant matching
def name_parts(name: str) -> list[str]:
    return normalize_name(name).split()


@lru_cache(maxsize=65536)
def compatible(a: str, b: str) -> float:
    """Score in [0,1]: could normalised names a and b refer to the same person?

    0.0 means incompatible. Exact match = 1.0. 'r iyer' vs 'ramesh iyer' = 0.85.
    Typos ('ramesh iyre') score via fuzzy ratio.
    """
    if a == b:
        return 1.0
    pa, pb = a.split(), b.split()
    if not pa or not pb:
        return 0.0
    # Surname must agree (exactly or by close fuzzy match) when both have 2+ parts.
    if len(pa) >= 2 and len(pb) >= 2:
        sa, sb = pa[-1], pb[-1]
        # OSA counts a transposition ("iyer"/"iyre") as one edit
        sur = 1.0 if sa == sb else (OSA.normalized_similarity(sa, sb) if sa[0] == sb[0] and min(len(sa), len(sb)) >= 4 else 0.0)
        if sur < 0.75:
            return 0.0
        fa, fb = pa[0], pb[0]
        if fa == fb:
            first = 1.0
        elif len(fa) == 1 or len(fb) == 1:
            first = 0.85 if fa[0] == fb[0] else 0.0
        else:
            r = fuzz.ratio(fa, fb) / 100
            first = r if r >= 0.8 else 0.0
        score = min(sur, first)
        return score if score >= 0.75 else 0.0
    # One side is a single word: first name only, e.g. "ramesh" vs "ramesh iyer"
    single, full = (pa, pb) if len(pa) == 1 else (pb, pa)
    if len(single[0]) >= 3 and single[0] == full[0]:
        return 0.8
    return 0.0


def variants(full_name: str) -> list[str]:
    """Surface spellings of a full name we proactively search for in free text."""
    parts = full_name.strip().split()
    if len(parts) < 2:
        return []
    first, last = parts[0], parts[-1]
    out = {
        f"{first[0]}. {last}",
        f"{first[0]} {last}",
        f"{first[0]}.{last}",
        f"{last}, {first}",
        f"{first} {last}",
    }
    if len(parts) > 2:
        out.add(" ".join(parts))
    return sorted(out)

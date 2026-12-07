"""Redaction policy: what to detect, what to do with it, and how tables are treated.

Everything that used to be hard-coded (types, actions, column rules, word lists, thresholds,
k-anonymity, NER backend, organisation-specific identifiers) lives in a YAML policy file.
`veil/policies/default.yaml` is the built-in policy; a custom file is deep-merged over it.

    from veil.policy import load_policy
    p = load_policy("acme.yaml")          # validates everything, raises PolicyError with every problem found
    veil.Session(policy=p)                # or policy="acme.yaml", or env VEIL_POLICY=acme.yaml
"""
from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import regex as re2
import yaml

from .entities import TOKEN_TYPE_RE, TOKEN_TYPES, register_token_type
from .recognizers import (
    NORMALIZERS, TYPE_NORMALIZER, DictionaryRecognizer, PatternRecognizer, PatternSpec, Recognizer,
    builtin_recognizers,
)
from .validators import VALIDATORS

POLICY_DIR = Path(__file__).resolve().parent / "policies"
DEFAULT_POLICY = POLICY_DIR / "default.yaml"
ACTIONS = {"tokenise", "generalise", "keep"}
GENERALISE_METHODS = {"age_band", "prefix"}
LADDER_STEPS = {"suppress_pincode", "widen_age_band"}
BUILTIN_TYPES = list(TOKEN_TYPES)  # snapshot before any policy registers custom types
_REDOS_PROBES = ["a" * 3000 + "!", "1" * 3000 + "x", "a1" * 1500 + "@", " " * 3000 + "x", "-." * 1500 + "!",
                 "A" * 3000 + "a"]


class PolicyError(ValueError):
    def __init__(self, problems: list[str], source: str = "policy"):
        self.problems = problems
        super().__init__(f"{source}: " + "; ".join(problems))


@dataclass
class ColumnRule:
    pattern: re.Pattern
    kind: str  # tokenise | generalise | scan
    type: str | None


@dataclass
class Policy:
    name: str
    source: str
    raw: dict
    review_threshold: float
    regex_timeout_ms: int
    ner: dict
    actions: dict[str, str]
    generalise: dict[str, dict]
    strong_types: set[str]
    k: int
    ladder: list[str]
    dictionaries: dict[str, set[str]]
    ignore_terms: set[str]
    ignore_patterns: list[re.Pattern]
    column_rules: list[ColumnRule]
    not_person_headers: re.Pattern
    quasi_identifiers: re.Pattern
    custom_types: list[str]
    recognizers: list[Recognizer] = field(default_factory=list)
    custom_recognizers: list[Recognizer] = field(default_factory=list)

    def action(self, type_: str | None) -> str:
        return self.actions.get(type_ or "", "tokenise")

    def enabled(self, type_: str) -> bool:
        return self.action(type_) != "keep"

    def is_ignored(self, value: str) -> bool:
        v = value.strip()
        if v.lower() in self.ignore_terms:
            return True
        return any(p.fullmatch(v) for p in self.ignore_patterns)

    def describe(self) -> dict:
        return {
            "name": self.name, "source": self.source, "review_threshold": self.review_threshold,
            "ner": self.ner, "actions": self.actions, "generalise": self.generalise,
            "strong_types": sorted(self.strong_types), "k_anonymity": {"k": self.k, "ladder": self.ladder},
            "dictionaries": {k: len(v) for k, v in self.dictionaries.items()},
            "ignore": {"terms": len(self.ignore_terms), "patterns": [p.pattern for p in self.ignore_patterns]},
            "columns": [{"match": r.pattern.pattern, "kind": r.kind, "type": r.type} for r in self.column_rules],
            "custom_types": self.custom_types, "token_types": list(TOKEN_TYPES),
            "recognizers": [r.describe() for r in self.recognizers],
        }


# --------------------------------------------------------------------------------------- loading
def _read(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise PolicyError([f"not valid YAML: {e}"], str(path)) from None
    if not isinstance(data, dict):
        raise PolicyError(["top level must be a mapping"], str(path))
    base = path.parent
    for key, files in (data.get("dictionaries") or {}).items():  # resolve paths relative to their own file
        data["dictionaries"][key] = [str((base / f).resolve()) for f in (files if isinstance(files, list) else [files])]
    for c in data.get("custom") or []:
        if isinstance(c, dict) and c.get("terms_file"):
            c["terms_file"] = str((base / c["terms_file"]).resolve())
    return data


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if k == "columns":  # the custom policy's column rules are checked first
            out[k] = list(v or []) + list(out.get(k) or [])
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = out[k] + [x for x in v if x not in out[k]]
        else:
            out[k] = v
    return out


def _load_words(files: list[str], problems: list[str]) -> set[str]:
    words: set[str] = set()
    for f in files:
        p = Path(f)
        if not p.exists():
            problems.append(f"dictionary file not found: {f}")
            continue
        for line in p.read_text().splitlines():
            line = line.split("#", 1)[0].strip().lower()
            if line:
                words.add(line)
    return words


def _check_regex(rx: str, where: str, timeout_ms: int, problems: list[str], flags: int = 0):
    try:
        pat = re2.compile(rx, flags)
    except re2.error as e:
        problems.append(f"{where}: invalid regex ({e})")
        return None
    limit = max(timeout_ms * 10, 250) / 1000
    for probe in _REDOS_PROBES:
        try:
            list(pat.finditer(probe, timeout=limit))
        except TimeoutError:
            problems.append(f"{where}: regex is too slow on adversarial input (possible catastrophic "
                            f"backtracking): {rx!r}")
            return None
    return pat


def load_policy(source: str | Path | dict | None = None) -> Policy:
    """Load the default policy merged with `source` (a path, a dict, or None for the default only)."""
    raw = _read(DEFAULT_POLICY)
    name = "default"
    src = str(DEFAULT_POLICY)
    if isinstance(source, (str, Path)):
        p = Path(source).expanduser()
        if not p.exists():
            raise PolicyError([f"file not found: {p}"], str(p))
        over = _read(p)
        raw, src = _merge(raw, over), str(p)
        name = over.get("name") or p.stem
    elif isinstance(source, dict):
        raw = _merge(raw, source)
        name, src = source.get("name", "inline"), "inline"
    return _build(raw, name, src)


def _build(raw: dict, name: str, src: str) -> Policy:
    problems: list[str] = []

    thr = raw.get("review_threshold", 0.8)
    if not isinstance(thr, (int, float)) or not 0 < thr <= 1:
        problems.append("review_threshold must be a number in (0, 1]")
    timeout_ms = int(raw.get("regex_timeout_ms", 50))

    ner = dict(raw.get("ner") or {"backend": "spacy"})
    from .ner import NER_BACKENDS

    if ner.get("backend") not in NER_BACKENDS:
        problems.append(f"ner.backend '{ner.get('backend')}' unknown (known: {', '.join(sorted(NER_BACKENDS))})")

    # custom types first: they may be referenced by `types` and `columns`
    custom_specs = [c for c in (raw.get("custom") or []) if c]
    custom_types: list[str] = []
    for i, c in enumerate(custom_specs):
        t = c.get("type") if isinstance(c, dict) else None
        if not t or not TOKEN_TYPE_RE.match(str(t)):
            problems.append(f"custom[{i}]: 'type' must be 3-16 upper-case letters/digits (e.g. EMPID)")
            continue
        if t not in BUILTIN_TYPES and t not in custom_types:
            custom_types.append(t)
    known_types = set(BUILTIN_TYPES) | set(custom_types)

    actions: dict[str, str] = {}
    for t, spec in (raw.get("types") or {}).items():
        a = (spec or {}).get("action", "tokenise") if isinstance(spec, dict) else spec
        if t not in known_types:
            problems.append(f"types.{t}: unknown type (built-in: {', '.join(BUILTIN_TYPES)}; or define it in custom)")
        if a not in ACTIONS:
            problems.append(f"types.{t}: action '{a}' must be one of {', '.join(sorted(ACTIONS))}")
        actions[t] = a
    for t in custom_types:
        actions.setdefault(t, "tokenise")

    generalise = raw.get("generalise") or {}
    for k, g in generalise.items():
        if (g or {}).get("method") not in GENERALISE_METHODS:
            problems.append(f"generalise.{k}: method must be one of {', '.join(sorted(GENERALISE_METHODS))}")

    strong = set(raw.get("strong_types") or [])
    for c in custom_specs:
        if isinstance(c, dict) and c.get("strong"):
            strong.add(c["type"])
    for t in strong - known_types:
        problems.append(f"strong_types: unknown type {t}")

    ka = raw.get("k_anonymity") or {}
    k = int(ka.get("k", 3))
    ladder = list(ka.get("ladder") or [])
    for step in ladder:
        if step not in LADDER_STEPS:
            problems.append(f"k_anonymity.ladder: unknown step '{step}' (known: {', '.join(sorted(LADDER_STEPS))})")

    dictionaries = {key: _load_words(files, problems) for key, files in (raw.get("dictionaries") or {}).items()}
    for key in ("first_names", "cities", "states", "stopwords"):
        dictionaries.setdefault(key, set())

    ig = raw.get("ignore") or {}
    ignore_terms = {str(t).strip().lower() for t in ig.get("terms") or []}
    ignore_patterns = [p for i, rx in enumerate(ig.get("patterns") or [])
                       if (p := _check_regex(rx, f"ignore.patterns[{i}]", timeout_ms, problems, re2.I)) is not None]

    rules: list[ColumnRule] = []
    for c in custom_specs:  # header hints of custom types are checked before the generic rules
        if isinstance(c, dict):
            for rx in c.get("columns") or []:
                raw.setdefault("columns", []).insert(0, {"match": rx, "type": c.get("type")})
    for i, r in enumerate(raw.get("columns") or []):
        try:
            pat = re.compile(r["match"])
        except (re.error, KeyError, TypeError) as e:
            problems.append(f"columns[{i}]: invalid rule ({e})")
            continue
        kind = r.get("action") or "tokenise"
        if kind not in ("tokenise", "generalise", "scan"):
            problems.append(f"columns[{i}]: action must be tokenise, generalise or scan")
        t = r.get("type")
        if kind != "scan" and t not in known_types | {"AGE", "PIN"}:
            problems.append(f"columns[{i}]: unknown type {t}")
        rules.append(ColumnRule(pat, kind, t))

    try:
        nph = re.compile(raw.get("not_person_headers") or r"(?!x)x")
        qi = re.compile(raw.get("quasi_identifiers") or r"(?!x)x")
    except re.error as e:
        problems.append(f"header pattern invalid: {e}")
        nph = qi = re.compile(r"(?!x)x")

    custom_recs: list[Recognizer] = []
    for i, c in enumerate(custom_specs):
        if not isinstance(c, dict) or not c.get("type") or not TOKEN_TYPE_RE.match(str(c["type"])):
            continue
        t, where = c["type"], f"custom[{i}] ({c['type']})"
        if c.get("validator") and c["validator"] not in VALIDATORS:
            problems.append(f"{where}: unknown validator '{c['validator']}' (known: {', '.join(sorted(VALIDATORS))})")
            continue
        if c.get("normalize") and c["normalize"] not in NORMALIZERS:
            problems.append(f"{where}: normalize must be one of {', '.join(sorted(NORMALIZERS))}")
        terms = list(c.get("terms") or [])
        if c.get("terms_file"):
            terms += sorted(_load_words([c["terms_file"]], problems))
        if not c.get("patterns") and not terms:
            problems.append(f"{where}: needs 'patterns' or 'terms'")
            continue
        conf = c.get("confidence", 0.9)
        if terms:
            custom_recs.append(DictionaryRecognizer(t, terms, confidence=conf, fuzzy=c.get("fuzzy"),
                                                    priority=int(c.get("priority", 0)), name=f"policy:{t}:terms"))
        specs = []
        for j, p in enumerate(c.get("patterns") or []):
            pc = p.get("confidence", conf) if isinstance(p, dict) else conf
            rx = p.get("regex") if isinstance(p, dict) else p
            if not isinstance(pc, (int, float)) or not 0 < pc <= 1:
                problems.append(f"{where}.patterns[{j}]: confidence must be in (0, 1]")
            if _check_regex(rx or "", f"{where}.patterns[{j}]", timeout_ms, problems) is not None:
                specs.append(PatternSpec(rx, float(pc), int(p.get("group", 0)) if isinstance(p, dict) else 0))
        if specs:
            custom_recs.append(PatternRecognizer(
                t, specs, context=c.get("context"), context_confidence=c.get("context_confidence"),
                validator=c.get("validator"), invalid_with_context=c.get("invalid_with_context"),
                require_context=bool(c.get("require_context")), priority=int(c.get("priority", 0)),
                source="policy", name=f"policy:{t}", timeout_ms=timeout_ms,
                flags=re2.I if c.get("ignore_case") else 0))

    if problems:
        raise PolicyError(problems, src)

    for c in custom_specs:  # only after validation succeeded: make the types known everywhere
        register_token_type(c["type"], digit_like=c.get("normalize") == "digits")
        if c.get("normalize"):
            TYPE_NORMALIZER[c["type"]] = c["normalize"]

    pol = Policy(
        name=name, source=src, raw=raw, review_threshold=float(thr), regex_timeout_ms=timeout_ms, ner=ner,
        actions=actions, generalise=generalise, strong_types=strong, k=k, ladder=ladder, dictionaries=dictionaries,
        ignore_terms=ignore_terms, ignore_patterns=ignore_patterns, column_rules=rules, not_person_headers=nph,
        quasi_identifiers=qi, custom_types=custom_types, custom_recognizers=custom_recs,
    )
    pol.recognizers = [r for r in builtin_recognizers() if pol.enabled(r.type)] + \
                      [r for r in custom_recs if pol.enabled(r.type)]
    return pol


# --------------------------------------------------------------------------------------- active policy
_active: Policy | None = None


def get_policy() -> Policy:
    """The process-wide default policy: $VEIL_POLICY if set, else the built-in default."""
    global _active
    if _active is None:
        _active = load_policy(os.environ.get("VEIL_POLICY") or None)
    return _active


def set_policy(policy: Policy | str | Path | dict | None) -> Policy:
    global _active
    _active = policy if isinstance(policy, Policy) else load_policy(policy)
    return _active


def resolve(policy: Policy | str | Path | dict | None) -> Policy:
    """Accept a Policy, a path/dict to load, or None for the process default."""
    if policy is None:
        return get_policy()
    return policy if isinstance(policy, Policy) else load_policy(policy)

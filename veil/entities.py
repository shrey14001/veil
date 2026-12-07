"""Core types shared by every part of Veil."""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict

# Token type names are deliberately distinctive words so that re-hydration can be
# lenient ("Person 17", "PERSON-17") without matching ordinary English.
TOKEN_TYPES = [
    "PERSON",
    "PHONE",
    "EMAIL",
    "ADDRESS",
    "AADHAAR",
    "PAN",
    "ACCOUNT",
    "CARD",
    "UPI",
    "IPADDR",
    "CUSTID",
    "DOB",
]

# Types whose values are mostly digits: compared on normalised digits by the guard.
DIGIT_TYPES = {"PHONE", "AADHAAR", "ACCOUNT", "CARD"}

# Below this confidence a detection is "uncertain" and is surfaced for review (policy: review_threshold).
REVIEW_THRESHOLD = 0.8

TOKEN_TYPE_RE = re.compile(r"^[A-Z][A-Z0-9]{2,15}$")
_types_version = 0


def register_token_type(name: str, digit_like: bool = False) -> None:
    """Add a token type (from a policy file) so redaction, re-hydration and the guard all know it."""
    global _types_version
    if not TOKEN_TYPE_RE.match(name):
        raise ValueError(f"token type '{name}' must be 3-16 upper-case letters/digits, starting with a letter")
    if name not in TOKEN_TYPES:
        TOKEN_TYPES.append(name)
        _types_version += 1
    if digit_like:
        DIGIT_TYPES.add(name)


def types_version() -> int:
    return _types_version


@dataclass
class Entity:
    type: str
    start: int
    end: int
    text: str
    confidence: float
    source: str  # regex | known | ner | heuristic | column | user
    token: str | None = None
    note: str | None = None
    priority: int = 0  # tie-breaker between overlapping detections of equal confidence
    threshold: float | None = None  # review threshold of the policy that produced it
    canonical: str | None = None  # the value to tokenise when it differs from the text (fuzzy dictionary hit)

    @property
    def uncertain(self) -> bool:
        return self.confidence < (REVIEW_THRESHOLD if self.threshold is None else self.threshold)

    def public(self, include_value: bool = False) -> dict:
        """Serialisable view. Raw text is only included for local UIs."""
        d = asdict(self)
        d["uncertain"] = self.uncertain
        d.pop("threshold")
        if not include_value:
            d.pop("text")
        return d


@dataclass
class RedactionResult:
    text: str
    entities: list[Entity] = field(default_factory=list)

    @property
    def uncertain(self) -> list[Entity]:
        return [e for e in self.entities if e.uncertain]

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in self.entities:
            out[e.type] = out.get(e.type, 0) + 1
        return out


@dataclass
class RehydrationResult:
    text: str
    replaced: int = 0
    unknown_tokens: list[str] = field(default_factory=list)
    variants: list[str] = field(default_factory=list)  # non-canonical spellings we fixed


class LeakError(RuntimeError):
    """Raised when an outbound payload contains a raw value from the vault."""

    def __init__(self, findings: list[dict]):
        self.findings = findings
        kinds = ", ".join(sorted({f["type"] + ":" + f["token"] for f in findings}))
        super().__init__(f"Blocked outbound payload: raw PII detected ({kinds})")

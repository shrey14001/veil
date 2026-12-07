"""Egress guard: the last check before any byte leaves the trusted boundary.

It does not trust the redactor. It independently scans the serialised outbound
payload for every raw value (and alias spelling) held in the vault, comparing
digit-heavy identifiers on normalised digits so "98765-43210" and "+91 9876543210"
are both caught. Findings report token + type, never the value itself.
"""
from __future__ import annotations

import hashlib
import json
import re

from .entities import DIGIT_TYPES, LeakError
from .recognizers import digits, normalize_phone
from .vault import Vault

_DIGIT_RUN = re.compile(r"\+?\d[\d\s\-().]{6,24}\d")


class EgressGuard:
    def __init__(self, vault: Vault, min_len: int = 4):
        self.vault = vault
        self.min_len = min_len
        self._ver = -1
        self._text_re: re.Pattern | None = None
        self._text_map: dict[str, tuple[str, str]] = {}
        self._digit_map: dict[str, tuple[str, str]] = {}

    def _build(self) -> None:
        if self._ver == self.vault.version:
            return
        text_map: dict[str, tuple[str, str]] = {}
        digit_map: dict[str, tuple[str, str]] = {}
        for token, type_, _value, aliases in self.vault.items():
            for a in aliases:
                a = a.strip()
                if type_ in DIGIT_TYPES:
                    d = digits(a)
                    if len(d) >= 8:
                        digit_map[d] = (type_, token)
                        if type_ == "PHONE":
                            k = normalize_phone(a)
                            if k:
                                digit_map[digits(k)] = (type_, token)
                elif len(a) >= self.min_len:
                    text_map[a.lower()] = (type_, token)
        alts = sorted(text_map, key=len, reverse=True)
        self._text_re = (
            re.compile(r"(?<![\w])(?:" + "|".join(map(re.escape, alts)) + r")(?![\w])", re.I) if alts else None
        )
        self._text_map, self._digit_map = text_map, digit_map
        self._ver = self.vault.version

    def scan(self, payload) -> list[dict]:
        self._build()
        s = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
        findings: list[dict] = []
        if self._text_re:
            for m in self._text_re.finditer(s):
                type_, token = self._text_map[m.group().lower()]
                findings.append({"type": type_, "token": token, "offset": m.start()})
        for m in _DIGIT_RUN.finditer(s):
            d = digits(m.group())
            hit = self._digit_map.get(d)
            if not hit and len(d) == 12 and d.startswith("91"):
                hit = self._digit_map.get(d[2:])
            if not hit and len(d) == 11 and d.startswith("0"):
                hit = self._digit_map.get(d[1:])
            if hit:
                findings.append({"type": hit[0], "token": hit[1], "offset": m.start()})
        return findings

    def check(self, payload) -> dict:
        """Raise LeakError if raw PII is present; otherwise return an audit record."""
        findings = self.scan(payload)
        s = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
        record = {
            "sha256": hashlib.sha256(s.encode()).hexdigest(),
            "bytes": len(s.encode()),
            "values_checked": len(self._text_map) + len(self._digit_map),
            "passed": not findings,
        }
        if findings:
            raise LeakError(findings)
        return record

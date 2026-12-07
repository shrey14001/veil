"""Named checksum / structure validators.

A recognizer (built-in or defined in a policy file) refers to a validator by name, e.g.
`validator: verhoeff`. A match that fails its validator is either dropped or kept at a
lower confidence when strong context words are nearby (see recognizers.PatternRecognizer).

Add your own:

    from veil.validators import register_validator

    @register_validator("my_id")
    def my_id(value: str) -> bool: ...
"""
from __future__ import annotations

import re
from typing import Callable

VALIDATORS: dict[str, Callable[[str], bool]] = {}


def register_validator(name: str):
    def deco(fn: Callable[[str], bool]):
        VALIDATORS[name] = fn
        return fn

    return deco


def get_validator(name: str | None) -> Callable[[str], bool] | None:
    if not name:
        return None
    try:
        return VALIDATORS[name]
    except KeyError:
        raise KeyError(f"unknown validator '{name}'. Known: {', '.join(sorted(VALIDATORS))}") from None


def digits(s: str) -> str:
    return re.sub(r"\D", "", s)


# ----------------------------------------------------------------------------- Verhoeff (Aadhaar)
# Dihedral group D5: multiplication table, position permutation, inverse.
# Catches every single-digit error and every adjacent transposition.
_VD = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
    [2, 3, 4, 0, 1, 7, 8, 9, 5, 6], [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
    [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
    [8, 7, 6, 5, 9, 3, 2, 1, 0, 4], [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_VP = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
    [5, 8, 0, 3, 7, 9, 6, 1, 4, 2], [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
    [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]
_VINV = [0, 4, 3, 2, 1, 5, 6, 7, 8, 9]


def verhoeff_valid(num: str) -> bool:
    num = digits(num)
    if not num:
        return False
    c = 0
    for i, ch in enumerate(reversed(num)):
        c = _VD[c][_VP[i % 8][int(ch)]]
    return c == 0


def verhoeff_check_digit(num: str) -> str:
    c = 0
    for i, ch in enumerate(reversed(digits(num))):
        c = _VD[c][_VP[(i + 1) % 8][int(ch)]]
    return str(_VINV[c])


# ----------------------------------------------------------------------------- Luhn (cards, IMEI)
def luhn_valid(num: str) -> bool:
    num = digits(num)
    if not num:
        return False
    total, alt = 0, False
    for ch in reversed(num):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


# ----------------------------------------------------------------------------- mod 97 (IBAN)
def mod97_valid(value: str) -> bool:
    s = re.sub(r"[\s-]", "", value).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", s):
        return False
    s = s[4:] + s[:4]
    return int("".join(str(int(ch, 36)) for ch in s)) % 97 == 1


# ----------------------------------------------------------------------------- GSTIN (India, mod 36)
_B36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_valid(value: str) -> bool:
    s = value.strip().upper()
    if not re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", s):
        return False
    total = 0
    for i, ch in enumerate(s[:14]):
        p = _B36.index(ch) * (1 if i % 2 == 0 else 2)
        total += p // 36 + p % 36
    return _B36[(36 - total % 36) % 36] == s[14]


# ----------------------------------------------------------------------------- structural checks
def pan_structure(value: str) -> bool:
    """PAN: 3 letters, holder-type letter (P person, C company, H HUF, F firm…), letter, 4 digits, letter."""
    return bool(re.fullmatch(r"[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z]", re.sub(r"[\s-]", "", value).upper()))


def ifsc_structure(value: str) -> bool:
    """IFSC: 4-letter bank code, a zero, 6-character branch code."""
    return bool(re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", value.strip().upper()))


register_validator("verhoeff")(verhoeff_valid)
register_validator("luhn")(luhn_valid)
register_validator("mod97")(mod97_valid)
register_validator("gstin")(gstin_valid)
register_validator("pan_structure")(pan_structure)
register_validator("ifsc_structure")(ifsc_structure)

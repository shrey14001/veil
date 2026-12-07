import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VEIL_HOME", str(ROOT / ".scratch" / "test-home"))

DATA = ROOT / "data"


@pytest.fixture(scope="session")
def ground_truth():
    return json.loads((DATA / "ground_truth.json").read_text())


def _digits(s):
    return re.sub(r"\D", "", s)


def find_leaks(blob: str, ground_truth: list[dict]) -> list[dict]:
    """Return every planted raw value that appears in `blob` (numbers compared on digits)."""
    low = blob.lower()
    dblob = re.sub(r"[\s\-()+./]", "", blob)
    leaks = []
    for g in ground_truth:
        v = g["value"]
        if g["type"] in ("PHONE", "AADHAAR", "ACCOUNT", "CARD"):
            d = _digits(v)
            key = d[-10:] if g["type"] == "PHONE" else d
            if len(key) >= 8 and key in dblob:
                leaks.append(g)
        elif len(v) >= 4 and re.search(r"(?<![\w])" + re.escape(v.lower()) + r"(?![\w])", low):
            leaks.append(g)
    return leaks


@pytest.fixture
def session(tmp_path):
    import veil
    from veil.audit import JsonlSink

    return veil.Session(vault_path=tmp_path / "vault.db", sink=JsonlSink(tmp_path / "logs"), user="test")

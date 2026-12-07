"""Encrypted token vault.

* Values (and every alias spelling) are encrypted with Fernet (AES-128-CBC + HMAC).
* Lookups use an HMAC of (namespace, type, normalised value), so the database can
  answer "have I seen this value?" without storing anything in plaintext.
* Namespaces isolate datasets: tokens are only consistent inside one namespace,
  which stops an LLM provider from linking people across unrelated uploads.

The vault file and key live on the user's machine (default ~/.veil). Nothing in
this module performs network I/O.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
import threading
import time
from pathlib import Path

from cryptography.fernet import Fernet

VEIL_HOME = Path(os.environ.get("VEIL_HOME", Path.home() / ".veil"))


def _load_key() -> bytes:
    env = os.environ.get("VEIL_VAULT_KEY")
    if env:
        return env.encode()
    VEIL_HOME.mkdir(parents=True, exist_ok=True)
    kf = VEIL_HOME / "vault.key"
    if not kf.exists():
        key = Fernet.generate_key()
        fd = os.open(kf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
    return kf.read_bytes().strip()


class Vault:
    def __init__(self, path: str | Path | None = None, key: bytes | None = None, namespace: str = "default"):
        if path is None:
            VEIL_HOME.mkdir(parents=True, exist_ok=True)
            path = VEIL_HOME / "vault.db"
        self.path = str(path)
        self.namespace = namespace
        key = key or _load_key()
        self._fernet = Fernet(key)
        self._hkey = hashlib.sha256(b"veil-lookup:" + key).digest()
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS entries(
                ns TEXT, token TEXT, type TEXT, value_enc BLOB, created REAL,
                PRIMARY KEY(ns, token));
            CREATE TABLE IF NOT EXISTS aliases(
                ns TEXT, lookup TEXT, token TEXT, value_enc BLOB,
                PRIMARY KEY(ns, lookup));
            CREATE TABLE IF NOT EXISTS counters(ns TEXT, type TEXT, n INTEGER, PRIMARY KEY(ns, type));
            """
        )
        self._cache: dict[str, tuple[str, str]] = {}  # token -> (type, value)
        self._aliases: dict[str, set[str]] = {}  # token -> raw alias spellings
        self._lookup_cache: dict[str, str] = {}
        self.version = 0  # bumps on every write; consumers rebuild matchers lazily
        self._load()

    # ----------------------------------------------------------------- internals
    def _h(self, type_: str, norm: str) -> str:
        msg = f"{self.namespace}\x1f{type_}\x1f{norm}".encode()
        return hmac.new(self._hkey, msg, hashlib.sha256).hexdigest()

    def _enc(self, s: str) -> bytes:
        return self._fernet.encrypt(s.encode())

    def _dec(self, b: bytes) -> str:
        return self._fernet.decrypt(b).decode()

    def _load(self) -> None:
        cur = self._db.execute("SELECT token, type, value_enc FROM entries WHERE ns=?", (self.namespace,))
        for token, type_, enc in cur:
            self._cache[token] = (type_, self._dec(enc))
        cur = self._db.execute("SELECT lookup, token, value_enc FROM aliases WHERE ns=?", (self.namespace,))
        for lookup, token, enc in cur:
            self._lookup_cache[lookup] = token
            if enc:
                self._aliases.setdefault(token, set()).add(self._dec(enc))

    # ----------------------------------------------------------------- public API
    def lookup(self, type_: str, norm: str) -> str | None:
        return self._lookup_cache.get(self._h(type_, norm))

    def create(self, type_: str, value: str, norm: str) -> str:
        with self._lock:
            existing = self.lookup(type_, norm)
            if existing:
                return existing
            row = self._db.execute("SELECT n FROM counters WHERE ns=? AND type=?", (self.namespace, type_)).fetchone()
            n = (row[0] if row else 0) + 1
            self._db.execute("INSERT OR REPLACE INTO counters VALUES(?,?,?)", (self.namespace, type_, n))
            token = f"{type_}_{n:03d}"
            self._db.execute(
                "INSERT INTO entries VALUES(?,?,?,?,?)", (self.namespace, token, type_, self._enc(value), time.time())
            )
            self._cache[token] = (type_, value)
            self._add_alias_locked(token, type_, norm, value)
            self._db.commit()
            self.version += 1
            return token

    def add_alias(self, token: str, type_: str, norm: str, raw: str) -> None:
        with self._lock:
            h = self._h(type_, norm)
            if self._lookup_cache.get(h) == token and raw in self._aliases.get(token, ()):
                return
            self._add_alias_locked(token, type_, norm, raw)
            self._db.commit()
            self.version += 1

    def _add_alias_locked(self, token: str, type_: str, norm: str, raw: str) -> None:
        h = self._h(type_, norm)
        self._db.execute("INSERT OR REPLACE INTO aliases VALUES(?,?,?,?)", (self.namespace, h, token, self._enc(raw)))
        self._lookup_cache[h] = token
        self._aliases.setdefault(token, set()).add(raw)

    def value(self, token: str) -> str | None:
        hit = self._cache.get(token)
        return hit[1] if hit else None

    def type_of(self, token: str) -> str | None:
        hit = self._cache.get(token)
        return hit[0] if hit else None

    def aliases(self, token: str) -> set[str]:
        return set(self._aliases.get(token, ())) | ({self.value(token)} if token in self._cache else set())

    def items(self):
        """(token, type, canonical value, aliases) for every entry in this namespace."""
        for token, (type_, value) in self._cache.items():
            yield token, type_, value, self.aliases(token)

    def mapping(self) -> dict[str, str]:
        return {t: v for t, (_, v) in self._cache.items()}

    def __len__(self) -> int:
        return len(self._cache)

    def close(self) -> None:
        self._db.close()

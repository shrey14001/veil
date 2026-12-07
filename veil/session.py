"""`veil.Session`: the SDK's main entry point.

    import veil
    s = veil.Session(user="analyst@acme")
    safe = s.redact_text("Call Ramesh Iyer on 98765 43210")      # -> "Call PERSON_001 on PHONE_001"
    answer = s.rehydrate("PERSON_001 owes the most")             # -> "Ramesh Iyer owes the most"

    @s.protect                       # wrap ANY function that talks to a model
    def ask(prompt: str) -> str: ...
"""
from __future__ import annotations

import functools
import time
import uuid

import pandas as pd

from .audit import SessionLogger, build_event
from .entities import RedactionResult, RehydrationResult
from .files import kind_of, read_table, read_text, redacted_name, write_table
from .guard import EgressGuard
from .redactor import Redactor
from .rehydrate import Rehydrator, StreamRehydrator
from .tabular import redact_dataframe
from .vault import Vault


class Session:
    def __init__(self, user: str = "local", source: str = "sdk", site: str | None = None,
                 namespace: str | None = None, vault: Vault | None = None, vault_path=None, sink=None,
                 use_ner: bool = True, session_id: str | None = None, policy=None):
        """policy: a veil.policy.Policy, a path to a policy YAML, a dict, or None ($VEIL_POLICY / default)."""
        self.session_id = session_id or uuid.uuid4().hex[:16]
        self.user, self.source, self.site = user, source, site
        self.vault = vault if vault is not None else Vault(vault_path, namespace=namespace or f"session:{self.session_id}")
        self.redactor = Redactor(self.vault, use_ner=use_ner, policy=policy)
        self.policy = self.redactor.policy
        self.rehydrator = Rehydrator(self.vault.value)
        self.guard = EgressGuard(self.vault)
        self.logger = SessionLogger(self.guard, sink)
        self.turn = 0
        self.outbound: list = []  # exact tokenised payloads that left the boundary
        self._counts: dict[str, int] = {}

    # ------------------------------------------------------------------ redaction
    def _count(self, counts: dict) -> None:
        for k, v in counts.items():
            self._counts[k] = self._counts.get(k, 0) + v

    def redact_text(self, text: str, use_ner: bool | None = None) -> RedactionResult:
        res = self.redactor.redact_text(text, use_ner=use_ner)
        self._count(res.counts())
        return res

    def redact(self, obj):
        """Recursively redact every string in a str / dict / list / tuple."""
        if isinstance(obj, str):
            return self.redact_text(obj).text
        if isinstance(obj, dict):
            return {k: self.redact(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return type(obj)(self.redact(v) for v in obj)
        return obj

    def redact_dataframe(self, df: pd.DataFrame, **kw):
        out, report = redact_dataframe(df, self.redactor, **kw)
        self._count(report["entity_counts"])
        return out, report

    def redact_file(self, data: bytes, filename: str, use_ner: bool = True):
        """Return (redacted bytes, safe filename, report). Filenames are redacted too."""
        stem_res = self.redactor.redact_text(filename.rsplit(".", 1)[0], use_ner=False)
        safe_name = redacted_name(stem_res.text + "." + filename.rsplit(".", 1)[-1])
        kind = kind_of(filename)
        if kind == "table":
            df = read_table(data, filename)
            red, report = self.redact_dataframe(df, use_ner=use_ner)
            report["kind"] = "table"
            return write_table(red, safe_name), safe_name, report
        if kind in ("text", "docx", "pdf"):
            text = read_text(data, filename)
            res = self.redact_text(text, use_ner=use_ner)
            report = {"kind": kind, "entity_counts": res.counts(),
                      "uncertain": [e.public(include_value=True) for e in res.uncertain]}
            return res.text.encode(), safe_name, report
        raise ValueError(f"Unsupported file type: {filename}")

    # ------------------------------------------------------------------ rehydration
    def rehydrate_text(self, text: str) -> RehydrationResult:
        return self.rehydrator.text(text)

    def rehydrate(self, obj):
        if isinstance(obj, pd.DataFrame):
            return self.rehydrator.dataframe(obj)
        if hasattr(obj, "model_dump"):
            obj = obj.model_dump()
        return self.rehydrator.obj(obj)

    def stream(self) -> StreamRehydrator:
        return StreamRehydrator(self.rehydrator)

    # ------------------------------------------------------------------ egress + logging
    def check_egress(self, payload) -> dict:
        """Guard + record the exact payload. Raises veil.LeakError on raw PII."""
        rec = self.guard.check(payload)
        self.outbound.append(payload)
        return rec

    def take_counts(self) -> dict:
        c, self._counts = self._counts, {}
        return c

    def log(self, *, payload, response, model=None, question=None, t_start=None, t_end=None,
            input_tokens=None, output_tokens=None, guard=None, unknown_tokens=None, status="ok", error=None,
            pii_counts=None, extra=None) -> dict:
        self.turn += 1
        t_end = t_end or time.time()
        extra = {"vault_ns": self.vault.namespace, **(extra or {})}
        doc = build_event(
            session_id=self.session_id, turn=self.turn, user=self.user, source=self.source, site=self.site,
            model=model, question=question, payload=payload, response=response,
            pii_counts=pii_counts if pii_counts is not None else self.take_counts(),
            t_start=t_start or t_end, t_end=t_end, input_tokens=input_tokens, output_tokens=output_tokens,
            guard=guard, unknown_tokens=unknown_tokens, status=status, error=error, extra=extra,
        )
        return self.logger.write(doc)

    def protect(self, fn=None, *, model: str | None = None):
        """Decorator: redact all string inputs, guard, call, re-hydrate the output, log."""

        def deco(f):
            @functools.wraps(f)
            def wrapper(*args, **kwargs):
                t0 = time.time()
                rargs, rkw = self.redact(list(args)), self.redact(kwargs)
                payload = {"args": rargs, "kwargs": rkw}
                rec = self.check_egress(payload)
                try:
                    result = f(*rargs, **rkw)
                except Exception as e:
                    self.log(payload=payload, response="", model=model, t_start=t0, guard=rec, status="error",
                             error=type(e).__name__)
                    raise
                raw = result.model_dump() if hasattr(result, "model_dump") else result
                rh = self.rehydrate_text(raw) if isinstance(raw, str) else None
                self.log(payload=payload, response=raw, model=model, t_start=t0, guard=rec,
                         unknown_tokens=rh.unknown_tokens if rh else None)
                return rh.text if rh else self.rehydrate(raw)

            return wrapper

        return deco(fn) if fn else deco

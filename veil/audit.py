"""Per-session interaction logging.

Every outbound call produces one event document. Only tokenised content is
logged; before a document is written it is itself run through the egress guard,
so a bug upstream cannot put raw PII into the logs.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .entities import LeakError
from .rehydrate import tokens_in
from .vault import VEIL_HOME

# USD per million tokens (input, output)
PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.0, 40.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5": (2.0, 10.0),
}


def cost_usd(model: str | None, input_tokens: int | None, output_tokens: int | None) -> float | None:
    if not model or input_tokens is None:
        return None
    p = PRICES.get(model)
    if not p:
        return None
    return round((input_tokens * p[0] + (output_tokens or 0) * p[1]) / 1e6, 6)


def now_iso(t: float | None = None) -> str:
    return datetime.fromtimestamp(t or time.time(), tz=timezone.utc).isoformat(timespec="milliseconds")


def build_event(*, session_id: str, turn: int, user: str, source: str, site: str | None, model: str | None,
                question: str | None, payload, response, pii_counts: dict, t_start: float, t_end: float,
                input_tokens: int | None = None, output_tokens: int | None = None, guard: dict | None = None,
                unknown_tokens=None, status: str = "ok", error: str | None = None, cost: float | None = None,
                extra: dict | None = None) -> dict:
    payload_s = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    response_s = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False, default=str)
    doc = {
        "event_id": uuid.uuid4().hex,
        "session_id": session_id,
        "turn": turn,
        "user": user,
        "source": source,
        "site": site or ("sdk" if source == "sdk" else None),
        "model": model,
        "ts": now_iso(t_start),
        "ts_end": now_iso(t_end),
        "latency_ms": int((t_end - t_start) * 1000),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost if cost is not None else cost_usd(model, input_tokens, output_tokens),
        "question": question,
        "payload": payload_s,
        "response": response_s,
        "pii_counts": {k: int(v) for k, v in (pii_counts or {}).items()},
        "pii_types": sorted(k for k, v in (pii_counts or {}).items() if v),
        "pii_total": int(sum((pii_counts or {}).values())),
        "tokens_sent": tokens_in(payload_s)[:500],
        "unknown_tokens": list(unknown_tokens or []),
        "guard": guard or {},
        "status": status,
        "error": error,
    }
    if extra:
        doc.update(extra)
    return doc


class JsonlSink:
    def __init__(self, directory: str | Path | None = None):
        self.dir = Path(directory or VEIL_HOME / "logs")
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, doc: dict) -> None:
        f = self.dir / f"veil-{doc['ts'][:10]}.jsonl"
        with self._lock, open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(doc, ensure_ascii=False) + "\n")


class HttpSink:
    """Ships events to the local Veil service (which indexes them into OpenSearch)."""

    def __init__(self, url: str):
        self.url = url.rstrip("/")

    def write(self, doc: dict) -> None:
        import httpx

        try:
            httpx.post(f"{self.url}/v1/logs", json=doc, timeout=5)
        except Exception:
            JsonlSink().write(doc)  # never lose an audit record


class StoreSink:
    def __init__(self, store):
        self.store = store

    def write(self, doc: dict) -> None:
        self.store.index(doc)


class MultiSink:
    def __init__(self, *sinks):
        self.sinks = sinks

    def write(self, doc: dict) -> None:
        for s in self.sinks:
            s.write(doc)


def default_sink():
    url = os.environ.get("VEIL_LOG_URL")
    return MultiSink(JsonlSink(), HttpSink(url)) if url else JsonlSink()


class SessionLogger:
    def __init__(self, guard, sink=None):
        self.guard = guard
        self.sink = sink or default_sink()

    def write(self, doc: dict) -> dict:
        try:
            self.guard.check({k: doc[k] for k in ("question", "payload", "response")})
        except LeakError as e:  # defence in depth: never persist raw PII
            doc["payload"] = doc["response"] = doc["question"] = "[withheld by guard]"
            doc["status"] = "guard_redacted_log"
            doc["error"] = str(e)
        self.sink.write(doc)
        return doc

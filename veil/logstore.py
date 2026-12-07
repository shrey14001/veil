"""Session-log storage and search.

OpenSearchStore  production backend: weekly indices veil-logs-YYYY.wWW, index template,
                 ISM retention policy (logsearch/*.json).
SqliteStore      zero-dependency fallback (SQLite FTS5) so the product works out of the box.

Both expose the same API: index / bulk / search / session / stats.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .vault import VEIL_HOME

LOGSEARCH = Path(__file__).resolve().parents[1] / "logsearch"
SUMMARY_FIELDS = ["event_id", "session_id", "turn", "user", "source", "site", "model", "status", "ts",
                  "latency_ms", "cost_usd", "pii_counts", "pii_total", "question", "input_tokens", "output_tokens"]


def _index_for(ts: str) -> str:
    """Weekly time-based indices (ISO week): veil-logs-2026.w48.

    At ~10-50k events/day a week is ~0.1-0.4M docs, a healthy shard; daily indices would mean
    hundreds of tiny shards for a 90-day retention window and slower fan-out. Switch to daily
    (same template) above ~10M events/day.
    """
    d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    y, w, _ = d.isocalendar()
    return f"veil-logs-{y}.w{w:02d}"


def _parse_range(ts_from: str | None, ts_to: str | None, last: str | None):
    if last:  # e.g. "7d", "24h"
        n, unit = int(last[:-1]), last[-1]
        delta = timedelta(days=n) if unit == "d" else timedelta(hours=n)
        ts_from = (datetime.now(timezone.utc) - delta).isoformat()
    return ts_from, ts_to


class OpenSearchStore:
    name = "opensearch"

    def __init__(self, url: str | None = None):
        from opensearchpy import OpenSearch

        self.url = url or os.environ.get("VEIL_OPENSEARCH_URL", "http://localhost:9200")
        self.client = OpenSearch(self.url, timeout=30)
        self.client.info()
        self.install()

    def install(self) -> None:
        tpl = json.loads((LOGSEARCH / "index_template.json").read_text())
        self.client.indices.put_index_template(name="veil-logs", body=tpl)
        try:
            pol = json.loads((LOGSEARCH / "ism_policy.json").read_text())
            self.client.transport.perform_request("PUT", "/_plugins/_ism/policies/veil-logs-retention", body=pol)
        except Exception:
            pass  # policy exists already, or ISM plugin not installed

    def index(self, doc: dict) -> None:
        self.client.index(index=_index_for(doc["ts"]), id=doc["event_id"], body=doc, refresh=False)

    def bulk(self, docs, chunk: int = 5000, threads: int = 4) -> int:
        from opensearchpy.helpers import parallel_bulk

        actions = ({"_index": _index_for(d["ts"]), "_id": d["event_id"], "_source": d} for d in docs)
        n = 0
        for ok, _ in parallel_bulk(self.client, actions, chunk_size=chunk, thread_count=threads,
                                   raise_on_error=True, request_timeout=120):
            n += ok
        return n

    def refresh(self):
        self.client.indices.refresh(index="veil-logs-*")

    def build_query(self, q=None, source=None, site=None, pii_type=None, user=None, model=None, status=None,
                    session_id=None, token=None, ts_from=None, ts_to=None, last=None):
        ts_from, ts_to = _parse_range(ts_from, ts_to, last)
        must, filt = [], []
        if q:
            must.append({"simple_query_string": {"query": q, "fields": ["payload", "response", "question"],
                                                 "default_operator": "and"}})
        for f, v in (("source", source), ("site", site), ("pii_types", pii_type), ("user", user), ("model", model),
                     ("status", status), ("session_id", session_id), ("tokens_sent", token)):
            if v:
                filt.append({"term": {f: v}})
        if ts_from or ts_to:
            r = {}
            if ts_from:
                r["gte"] = ts_from
            if ts_to:
                r["lte"] = ts_to
            filt.append({"range": {"ts": r}})
        return {"bool": {"must": must or [{"match_all": {}}], "filter": filt}}

    def search(self, size: int = 50, from_: int = 0, group_sessions: bool = False, **kw) -> dict:
        body = {"query": self.build_query(**kw), "size": size, "from": from_, "_source": SUMMARY_FIELDS,
                "sort": [{"ts": "desc"}], "track_total_hits": True}
        if group_sessions:
            body["collapse"] = {"field": "session_id"}
            body["aggs"] = {"sessions": {"cardinality": {"field": "session_id"}}}
        t = time.perf_counter()
        r = self.client.search(index="veil-logs-*", body=body)
        out = {"total": r["hits"]["total"]["value"], "took_ms": r["took"],
               "wall_ms": round((time.perf_counter() - t) * 1000, 2),
               "hits": [h["_source"] for h in r["hits"]["hits"]]}
        if group_sessions:
            out["sessions"] = r["aggregations"]["sessions"]["value"]
        return out

    def session(self, session_id: str) -> list[dict]:
        r = self.client.search(index="veil-logs-*", body={
            "query": {"term": {"session_id": session_id}}, "size": 1000, "sort": [{"ts": "asc"}]})
        return [h["_source"] for h in r["hits"]["hits"]]

    def stats(self) -> dict:
        r = self.client.search(index="veil-logs-*", body={"size": 0, "aggs": {
            "source": {"terms": {"field": "source"}}, "site": {"terms": {"field": "site"}},
            "pii": {"terms": {"field": "pii_types", "size": 20}},
            "sessions": {"cardinality": {"field": "session_id"}}}}, params={"track_total_hits": "true"})
        a = r["aggregations"]
        return {"events": r["hits"]["total"]["value"], "sessions": a["sessions"]["value"],
                "by_source": {b["key"]: b["doc_count"] for b in a["source"]["buckets"]},
                "by_site": {b["key"]: b["doc_count"] for b in a["site"]["buckets"]},
                "by_pii_type": {b["key"]: b["doc_count"] for b in a["pii"]["buckets"]}}


class SqliteStore:
    name = "sqlite"

    def __init__(self, path: str | Path | None = None):
        path = path or VEIL_HOME / "logs.db"
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.Lock()
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS events(
              rid INTEGER PRIMARY KEY, event_id TEXT UNIQUE, session_id TEXT, ts TEXT, source TEXT, site TEXT,
              user TEXT, model TEXT, status TEXT, pii_types TEXT, tokens TEXT, doc TEXT);
            CREATE INDEX IF NOT EXISTS ev_session ON events(session_id, ts);
            CREATE INDEX IF NOT EXISTS ev_ts ON events(ts);
            CREATE INDEX IF NOT EXISTS ev_src ON events(source, site, ts);
            CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(question, payload, response, content='');
        """)

    def index(self, doc: dict) -> None:
        self.bulk([doc])

    def bulk(self, docs, **_) -> int:
        n = 0
        with self.lock:
            for d in docs:
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO events(event_id, session_id, ts, source, site, user, model, status, "
                    "pii_types, tokens, doc) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (d["event_id"], d["session_id"], d["ts"], d.get("source"), d.get("site"), d.get("user"),
                     d.get("model"), d.get("status"), " " + " ".join(d.get("pii_types") or []) + " ",
                     " " + " ".join(d.get("tokens_sent") or []) + " ", json.dumps(d, ensure_ascii=False)))
                if cur.rowcount:
                    self.db.execute("INSERT INTO events_fts(rowid, question, payload, response) VALUES(?,?,?,?)",
                                    (cur.lastrowid, d.get("question") or "", d.get("payload") or "",
                                     d.get("response") or ""))
                    n += 1
            self.db.commit()
        return n

    def refresh(self):
        pass

    def search(self, q=None, source=None, site=None, pii_type=None, user=None, model=None, status=None,
               session_id=None, token=None, ts_from=None, ts_to=None, last=None, size=50, from_=0,
               group_sessions=False) -> dict:
        ts_from, ts_to = _parse_range(ts_from, ts_to, last)
        where, args = [], []
        if q:
            terms = " ".join('"' + t.replace('"', "") + '"' for t in q.split())
            where.append("rid IN (SELECT rowid FROM events_fts WHERE events_fts MATCH ?)")
            args.append(terms)
        for col, v in (("source", source), ("site", site), ("user", user), ("model", model), ("status", status),
                       ("session_id", session_id)):
            if v:
                where.append(f"{col} = ?")
                args.append(v)
        if pii_type:
            where.append("pii_types LIKE ?")
            args.append(f"% {pii_type} %")
        if token:
            where.append("tokens LIKE ?")
            args.append(f"% {token} %")
        if ts_from:
            where.append("ts >= ?")
            args.append(ts_from)
        if ts_to:
            where.append("ts <= ?")
            args.append(ts_to)
        w = (" WHERE " + " AND ".join(where)) if where else ""
        t = time.perf_counter()
        total = self.db.execute(f"SELECT COUNT(*) FROM events{w}", args).fetchone()[0]
        sql = f"SELECT doc FROM events{w} ORDER BY ts DESC LIMIT ? OFFSET ?"
        if group_sessions:
            sql = (f"SELECT doc FROM events WHERE rid IN (SELECT MAX(rid) FROM events{w} GROUP BY session_id) "
                   f"ORDER BY ts DESC LIMIT ? OFFSET ?")
        rows = self.db.execute(sql, args + [size, from_]).fetchall()
        hits = []
        for (doc,) in rows:
            d = json.loads(doc)
            hits.append({k: d.get(k) for k in SUMMARY_FIELDS})
        out = {"total": total, "took_ms": round((time.perf_counter() - t) * 1000, 2), "hits": hits}
        if group_sessions:
            out["sessions"] = self.db.execute(f"SELECT COUNT(DISTINCT session_id) FROM events{w}", args).fetchone()[0]
        return out

    def session(self, session_id: str) -> list[dict]:
        rows = self.db.execute("SELECT doc FROM events WHERE session_id=? ORDER BY ts", (session_id,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def stats(self) -> dict:
        ev = self.db.execute("SELECT COUNT(*), COUNT(DISTINCT session_id) FROM events").fetchone()
        src = dict(self.db.execute("SELECT source, COUNT(*) FROM events GROUP BY source").fetchall())
        site = dict(self.db.execute("SELECT site, COUNT(*) FROM events GROUP BY site").fetchall())
        pii: dict[str, int] = {}
        for (p,) in self.db.execute("SELECT pii_types FROM events"):
            for t in p.split():
                pii[t] = pii.get(t, 0) + 1
        return {"events": ev[0], "sessions": ev[1], "by_source": src, "by_site": site, "by_pii_type": pii}


def get_store():
    backend = os.environ.get("VEIL_LOG_BACKEND", "auto")
    if backend in ("auto", "opensearch"):
        try:
            return OpenSearchStore()
        except Exception:
            if backend == "opensearch":
                raise
    return SqliteStore()

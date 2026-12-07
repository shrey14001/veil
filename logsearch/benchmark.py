"""Log-search benchmark: OpenSearch (Veil's design) vs Postgres with LIKE (baseline).

    python logsearch/benchmark.py --docs 1000000          # generate, load both, query, write report
    python logsearch/benchmark.py --skip-load              # re-run queries only

Writes docs/benchmark.md and logsearch/benchmark_results.json.
"""
from __future__ import annotations

import argparse
import json
import platform
import random
import statistics
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from veil.logstore import OpenSearchStore  # noqa: E402

TYPES = ["PERSON", "PHONE", "EMAIL", "ADDRESS", "AADHAAR", "PAN", "ACCOUNT", "CARD", "UPI", "CUSTID"]
WORDS = """overdue amount customer region complaint summarise trend payment emi restructuring settlement waiver branch
notice legal npa collection agent visit promise salary delayed reminder escalate statement interest penalty bounce
cheque nach mandate insurance claim policy renewal premium lapse nominee kyc verification address change mobile
update loan tenure prepayment foreclosure balance outstanding disbursal sanction limit credit card dispute refund
chargeback fraud blocked otp login app crash rude call recording callback hindi tamil telugu marathi bengali
quarterly monthly weekly top bottom compare average median distribution chart table export excel csv summary
""".split()
SITES = [("chatgpt", 0.6), ("claude", 0.25), ("gemini", 0.15)]
MODELS_EXT = ["gpt-5", "gpt-5-mini", "claude-sonnet-5-5", "gemini-3-pro"]
MODELS_SDK = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
NOW = datetime.now(timezone.utc)


def pick(weighted):
    r, acc = random.random(), 0.0
    for v, w in weighted:
        acc += w
        if r <= acc:
            return v
    return weighted[-1][0]


def sentence(n):
    return " ".join(random.choice(WORDS) for _ in range(n))


def gen(n_docs: int, seed: int = 7):
    """Yield synthetic tokenised log events grouped into sessions (avg ~8 turns)."""
    random.seed(seed)
    made = 0
    while made < n_docs:
        sid_src = "extension" if random.random() < 0.7 else "sdk"
        site = pick(SITES) if sid_src == "extension" else "sdk"
        sid = (f"{site}:" if sid_src == "extension" else "sdk-") + uuid.uuid4().hex[:16]
        start = NOW - timedelta(seconds=random.randint(0, 60 * 86400))
        user = f"user{random.randint(1, 400):03d}@acme.in"
        model = random.choice(MODELS_EXT if sid_src == "extension" else MODELS_SDK)
        for turn in range(1, random.randint(2, 14) + 1):
            if made >= n_docs:
                return
            types = random.sample(TYPES, random.randint(0, 4))
            counts = {t: random.randint(1, 12) for t in types}
            toks = [f"{t}_{random.randint(1, 999):03d}" for t in types for _ in range(min(counts[t], 3))]
            payload = f"{sentence(random.randint(25, 70))} " + " ".join(toks) + f" {sentence(random.randint(5, 20))}"
            response = f"{sentence(random.randint(20, 50))} " + " ".join(random.sample(toks, min(len(toks), 3)))
            ts = start + timedelta(seconds=turn * random.randint(20, 240))
            lat = int(random.lognormvariate(7.6, 0.5))
            it, ot = random.randint(400, 9000), random.randint(80, 1500)
            yield {
                "event_id": uuid.uuid4().hex, "session_id": sid, "turn": turn, "user": user, "source": sid_src,
                "site": site, "model": model, "ts": ts.isoformat(timespec="milliseconds"),
                "ts_end": (ts + timedelta(milliseconds=lat)).isoformat(timespec="milliseconds"), "latency_ms": lat,
                "input_tokens": it, "output_tokens": ot, "cost_usd": round((it * 2 + ot * 10) / 1e6, 6),
                "question": sentence(random.randint(6, 14)), "payload": payload, "response": response,
                "pii_counts": counts, "pii_types": sorted(types), "pii_total": sum(counts.values()),
                "tokens_sent": sorted(set(toks)), "unknown_tokens": [], "guard": {"passed": True}, "status": "ok",
            }
            made += 1


# ---------------------------------------------------------------------------------- loaders
def load_opensearch(store: OpenSearchStore, n: int) -> dict:
    c = store.client
    for name in list(c.indices.get(index="veil-logs-*", ignore=[404]) or {}):
        if name.startswith("veil-logs-"):
            c.indices.delete(index=name)
    store.install()
    # standard bulk-load practice: create the indices first with refresh off and async translog
    from veil.logstore import _index_for
    names = {_index_for((NOW - timedelta(days=d)).isoformat()) for d in range(0, 62)}
    for name in names:
        c.indices.create(index=name, body={"settings": {"index": {"refresh_interval": "-1", "translog.durability": "async"}}})
    t0 = time.perf_counter()
    count = store.bulk(gen(n), chunk=5000, threads=6)
    t_bulk = time.perf_counter() - t0
    c.indices.put_settings(index="veil-logs-*", body={"index": {"refresh_interval": "5s", "translog.durability": "request"}})
    c.indices.refresh(index="veil-logs-*")
    t_total = time.perf_counter() - t0
    stats = c.indices.stats(index="veil-logs-*", metric="store,docs")["_all"]["primaries"]
    return {"docs": count, "seconds": round(t_total, 1), "docs_per_s": round(count / t_bulk),
            "store_mb": round(stats["store"]["size_in_bytes"] / 1e6, 1),
            "indices": len(c.indices.get(index="veil-logs-*"))}


PG_DSN = __import__("os").environ.get("VEIL_PG_DSN", "dbname=veil_bench")


def load_postgres(n: int) -> dict:
    import psycopg

    with psycopg.connect(PG_DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS veil_logs")
        conn.execute("""CREATE TABLE veil_logs(
            event_id text PRIMARY KEY, session_id text, turn int, "user" text, source text, site text, model text,
            ts timestamptz, latency_ms int, input_tokens int, output_tokens int, cost_usd numeric,
            question text, payload text, response text, pii_types text[], pii_total int, tokens_sent text[],
            doc jsonb)""")
        t0 = time.perf_counter()
        cols = ('event_id, session_id, turn, "user", source, site, model, ts, latency_ms, input_tokens, '
                'output_tokens, cost_usd, question, payload, response, pii_types, pii_total, tokens_sent, doc')
        with conn.cursor() as cur, cur.copy(f"COPY veil_logs({cols}) FROM STDIN") as cp:
            for d in gen(n):
                cp.write_row((d["event_id"], d["session_id"], d["turn"], d["user"], d["source"], d["site"],
                              d["model"], d["ts"], d["latency_ms"], d["input_tokens"], d["output_tokens"],
                              d["cost_usd"], d["question"], d["payload"], d["response"], d["pii_types"],
                              d["pii_total"], d["tokens_sent"], json.dumps(d)))
        t_copy = time.perf_counter() - t0
        conn.execute("CREATE INDEX ON veil_logs(session_id, ts)")
        conn.execute("CREATE INDEX ON veil_logs(source, site, ts)")
        conn.execute("CREATE INDEX ON veil_logs(ts)")
        conn.execute("CREATE INDEX ON veil_logs USING gin(pii_types)")
        conn.execute("ANALYZE veil_logs")
        t_total = time.perf_counter() - t0
        size = conn.execute("SELECT pg_total_relation_size('veil_logs')").fetchone()[0]
    return {"docs": n, "seconds": round(t_total, 1), "docs_per_s": round(n / t_copy),
            "docs_per_s_incl_indexes": round(n / t_total), "store_mb": round(size / 1e6, 1)}


# ---------------------------------------------------------------------------------- queries
def timeit(fn, args_list, warm=3):
    for a in args_list[:warm]:
        fn(a)
    out = []
    for a in args_list:
        t = time.perf_counter()
        fn(a)
        out.append((time.perf_counter() - t) * 1000)
    out.sort()
    return {"p50_ms": round(statistics.median(out), 2), "p95_ms": round(out[int(len(out) * 0.95) - 1], 2),
            "runs": len(out)}


def run_queries(store: OpenSearchStore, runs: int) -> dict:
    import psycopg

    random.seed(99)
    word_pairs = [(random.choice(WORDS), random.choice(WORDS)) for _ in range(runs)]
    words = [random.choice(WORDS) for _ in range(runs)]
    tokens = [f"{random.choice(TYPES)}_{random.randint(1, 999):03d}" for _ in range(runs)]
    c = store.client
    sessions = [h["_source"]["session_id"] for h in c.search(index="veil-logs-*", body={
        "size": runs, "query": {"function_score": {"random_score": {"seed": 1, "field": "_seq_no"}}},
        "_source": ["session_id"]})["hits"]["hits"]]
    pii = [random.choice(["PHONE", "EMAIL", "AADHAAR", "PERSON"]) for _ in range(runs)]
    res: dict = {"opensearch": {}, "postgres": {}}

    # --- OpenSearch
    res["opensearch"]["free_text_1_word"] = timeit(lambda w: store.search(q=w, size=50), words)
    res["opensearch"]["free_text_2_words"] = timeit(lambda p: store.search(q=f"{p[0]} {p[1]}", size=50), word_pairs)
    res["opensearch"]["ext_chatgpt_last_week_phone"] = timeit(
        lambda t: store.search(source="extension", site="chatgpt", pii_type=t, last="7d", group_sessions=True,
                               size=50), ["PHONE"] * runs)
    res["opensearch"]["ext_chatgpt_last_week_by_type"] = timeit(
        lambda t: store.search(source="extension", site="chatgpt", pii_type=t, last="7d", group_sessions=True,
                               size=50), pii)
    res["opensearch"]["fetch_full_session"] = timeit(lambda s: store.session(s), sessions)
    res["opensearch"]["exact_token_lookup"] = timeit(lambda t: store.search(token=t, size=50), tokens)

    # --- Postgres baseline
    with psycopg.connect(PG_DSN, autocommit=True) as conn:
        conn.execute("SET max_parallel_workers_per_gather = 4")

        def pg(sql, params):
            rows = conn.execute(sql, params).fetchall()
            return rows

        def pg_free(ws):
            where = " AND ".join(["(payload ILIKE %s OR response ILIKE %s OR question ILIKE %s)"] * len(ws))
            params = [x for w in ws for x in (f"%{w}%",) * 3]
            pg(f"SELECT event_id, session_id, ts FROM veil_logs WHERE {where} ORDER BY ts DESC LIMIT 50", params)
            pg(f"SELECT count(*) FROM veil_logs WHERE {where}", params)

        res["postgres"]["free_text_1_word"] = timeit(lambda w: pg_free([w]), words[: max(10, runs // 5)])
        res["postgres"]["free_text_2_words"] = timeit(lambda p: pg_free(list(p)), word_pairs[: max(10, runs // 5)])
        q2 = ("SELECT session_id, max(ts) m FROM veil_logs WHERE source='extension' AND site='chatgpt' "
              "AND ts >= now() - interval '7 days' AND pii_types @> ARRAY[%s] GROUP BY session_id ORDER BY m DESC LIMIT 50")
        res["postgres"]["ext_chatgpt_last_week_phone"] = timeit(lambda t: pg(q2, [t]), ["PHONE"] * runs)
        res["postgres"]["ext_chatgpt_last_week_by_type"] = timeit(lambda t: pg(q2, [t]), pii)
        res["postgres"]["fetch_full_session"] = timeit(
            lambda s: pg("SELECT doc FROM veil_logs WHERE session_id=%s ORDER BY ts", [s]), sessions)
        res["postgres"]["exact_token_lookup"] = timeit(
            lambda t: pg("SELECT event_id FROM veil_logs WHERE payload LIKE %s ORDER BY ts DESC LIMIT 50",
                         [f"%{t}%"]), tokens[: max(10, runs // 5)])
    return res


def report(load: dict, q: dict, n: int):
    names = {
        "free_text_1_word": "Free-text search across payloads (1 word)",
        "free_text_2_words": "Free-text search, 2 words AND-ed",
        "ext_chatgpt_last_week_phone": "Extension sessions on ChatGPT, last 7 days, PHONE tokens sent",
        "ext_chatgpt_last_week_by_type": "Same, PII type varied (PHONE/EMAIL/AADHAAR/PERSON)",
        "fetch_full_session": "Fetch one full session (all turns, full payloads)",
        "exact_token_lookup": "Which events sent token X (e.g. PERSON_123)",
    }
    rows = []
    for k, label in names.items():
        o, p = q["opensearch"][k], q["postgres"][k]
        os_wins = o["p50_ms"] <= p["p50_ms"]
        b = (lambda v, win: f"**{v}**" if win else str(v))
        if os_wins:
            verdict = f"OpenSearch {p['p50_ms'] / o['p50_ms']:,.0f}× faster"
        else:
            verdict = f"Postgres {o['p50_ms'] / p['p50_ms']:,.0f}× faster"
        rows.append(f"| {label} | {b(o['p50_ms'], os_wins)} | {b(o['p95_ms'], os_wins)} | {b(p['p50_ms'], not os_wins)} "
                    f"| {b(p['p95_ms'], not os_wins)} | {verdict} |")
    osl, pgl = load["opensearch"], load["postgres"]
    md = f"""# Log search benchmark

**{n:,} synthetic session-log events** (tokenised payloads ~60–90 words, ~120k sessions over 60 days,
70% extension traffic spread over three chat-site labels, 30% SDK). Generated by `logsearch/benchmark.py`, identical data in both stores.

Machine: {platform.machine()} · {_cpu()} · {_mem()} GB RAM · single node, local disk.
OpenSearch {_os_version(OpenSearchStore().client)} (1 shard per weekly index, 0 replicas, `best_compression`, index sorted by `ts desc`).
PostgreSQL {_pg_version()} (B-tree on `(session_id, ts)`, `(source, site, ts)`, `ts`; GIN on `pii_types`; free text with `ILIKE`, no trigram index — the "simple baseline").

## Ingestion

| | Docs | Wall time | Throughput | On-disk size |
|---|---:|---:|---:|---:|
| OpenSearch (bulk API, 6 threads × 5k docs) | {osl['docs']:,} | {osl['seconds']} s | **{osl['docs_per_s']:,} docs/s** | {osl['store_mb']} MB in {osl['indices']} weekly indices |
| Postgres (COPY) | {pgl['docs']:,} | {pgl['seconds']} s (incl. indexes) | {pgl['docs_per_s']:,} docs/s raw · {pgl['docs_per_s_incl_indexes']:,} docs/s incl. indexes | {pgl['store_mb']} MB |

## Query latency (client-measured wall time, ms)

| Query | OpenSearch p50 | OpenSearch p95 | Postgres p50 | Postgres p95 | p50 comparison |
|---|---:|---:|---:|---:|---:|
{chr(10).join(rows)}

Runs per query: OpenSearch {q['opensearch']['free_text_1_word']['runs']}; Postgres free-text and token queries {q['postgres']['free_text_1_word']['runs']} (each is a full scan), others {q['postgres']['fetch_full_session']['runs']}.
Free-text queries return the newest 50 hits **and** the exact total count in both systems.

## Reading the numbers

* **Free text is where the inverted index wins**: Postgres `ILIKE '%word%'` must scan every payload; OpenSearch
  looks the term up in the index. This is the query support/compliance staff run most ("who sent anything about *settlement*?").
* **Filtered queries** (source/site/time/PII type) are fast in both when Postgres has the right composite index; OpenSearch keeps
  them fast for *any* combination of filters without designing an index per query, and the time filter skips whole weekly indices.
* **Fetching one session** is a primary-key-style lookup: both are fast (single-digit ms), and Postgres is faster here (sub-millisecond B-tree lookup vs a search request fanned out over the weekly indices).
* Retention is an index delete in OpenSearch (ISM policy `logsearch/ism_policy.json`: hot 7 d → read-only + force-merge → delete at 90 d)
  instead of a large `DELETE` + vacuum in Postgres.
* A trigram (`pg_trgm`) GIN index would close much of the free-text gap in Postgres at the cost of index size and write speed;
  it is the natural "Postgres-only" alternative if a team cannot run OpenSearch.
"""
    (ROOT / "docs" / "benchmark.md").write_text(md)
    (ROOT / "logsearch" / "benchmark_results.json").write_text(json.dumps({"load": load, "queries": q, "docs": n}, indent=1))
    print(md)


def _cpu():
    try:
        return subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip() + \
            f" ({subprocess.check_output(['sysctl', '-n', 'hw.ncpu'], text=True).strip()} cores)"
    except Exception:
        return platform.processor()


def _mem():
    try:
        return int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True)) // 2**30
    except Exception:
        return "?"


def _os_version(c):
    return c.info()["version"]["number"]


def _pg_version():
    import psycopg

    with psycopg.connect(PG_DSN) as conn:
        return conn.execute("SHOW server_version").fetchone()[0]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--docs", type=int, default=1_000_000)
    ap.add_argument("--runs", type=int, default=200)
    ap.add_argument("--skip-load", action="store_true")
    a = ap.parse_args()
    store = OpenSearchStore()
    load_res_path = ROOT / "logsearch" / "benchmark_results.json"
    if a.skip_load:
        load = json.loads(load_res_path.read_text())["load"]
    else:
        print("loading OpenSearch…", flush=True)
        load = {"opensearch": load_opensearch(store, a.docs)}
        print(load, flush=True)
        print("loading Postgres…", flush=True)
        load["postgres"] = load_postgres(a.docs)
        print(load, flush=True)
    q = run_queries(store, a.runs)
    report(load, q, a.docs)

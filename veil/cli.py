"""Command line: `veil serve | ask | redact | audit | policy`.

Every command honours $VEIL_POLICY (path to a policy YAML); `redact` and `ask` also take --policy.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv=None):
    p = argparse.ArgumentParser(prog="veil", description="PII-safe proxy between your data and any AI agent")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the local service (extension companion, demo, log viewer)")
    s.add_argument("--port", type=int, default=8765)

    a = sub.add_parser("ask", help="ask a question about a CSV/XLSX with the analyst agent")
    a.add_argument("file")
    a.add_argument("question")
    a.add_argument("--show-payload", action="store_true", help="print exactly what was sent to the model")
    a.add_argument("--simulated", action="store_true", help="use the scripted model (no API key needed)")
    a.add_argument("--provider", choices=["auto", "anthropic", "gemini"], default="auto",
                   help="model provider (auto: ANTHROPIC_API_KEY, then GEMINI_API_KEY)")
    a.add_argument("--model", help="model id (default: $VEIL_MODEL / $VEIL_GEMINI_MODEL)")

    r = sub.add_parser("redact", help="write a redacted copy of a file and print the report")
    r.add_argument("file")
    r.add_argument("-o", "--out")

    a.add_argument("--policy", help="policy YAML (default: $VEIL_POLICY or the built-in policy)")
    r.add_argument("--policy", help="policy YAML (default: $VEIL_POLICY or the built-in policy)")

    po = sub.add_parser("policy", help="validate a policy file and show what it detects and does")
    po.add_argument("action", choices=["check", "show"])
    po.add_argument("file", nargs="?", help="policy YAML (default: $VEIL_POLICY or the built-in policy)")
    po.add_argument("--test", metavar="TEXT", help="also redact this sample text with the policy")

    au = sub.add_parser("audit", help="re-scan logged payloads against the vault for raw PII")
    au.add_argument("--logs", default=None, help="directory of .jsonl logs (default ~/.veil/logs)")

    args = p.parse_args(argv)
    if getattr(args, "policy", None):
        from .policy import PolicyError, set_policy

        try:
            set_policy(args.policy)
        except PolicyError as e:
            sys.exit(f"invalid policy: {e}")

    if args.cmd == "serve":
        from .server.app import main as serve

        print(f"Veil running on http://127.0.0.1:{args.port}  (demo: /demo · logs: /logs)")
        serve(port=args.port)
    elif args.cmd == "ask":
        from .agent import Analyst, ChatAnalyst, resolve_provider

        kw = {"model": args.model} if args.model else {}
        provider = None if args.simulated else resolve_provider(args.provider)
        if provider is None:
            if not args.simulated:
                print("No API key for the chosen provider (ANTHROPIC_API_KEY or GEMINI_API_KEY): "
                      "using the simulated model.", file=sys.stderr)
            from .testing import ScriptedClaude

            kw["client"] = ScriptedClaude()
        cls = ChatAnalyst if provider == "gemini" else Analyst
        an = cls.from_file(args.file, **kw)
        res = an.ask(args.question)
        an.close()
        if args.show_payload:
            print("=== What the agent saw (exact payloads) ===")
            print(json.dumps(res.payloads, indent=1, ensure_ascii=False, default=str)[:20000])
            print("\n=== What the agent answered ===")
            print(res.answer_tokenised)
        print("\n=== What you get ===")
        print(res.answer)
        for c in res.charts:
            print("chart:", c["user"])
        for f in res.files:
            print("file:", f["user"])
        if res.unknown_tokens:
            print("warning: model referred to unknown tokens:", ", ".join(res.unknown_tokens))
    elif args.cmd == "redact":
        from .session import Session

        s = Session()
        src = Path(args.file)
        out, name, report = s.redact_file(src.read_bytes(), src.name)
        dst = Path(args.out or src.with_name("redacted_" + name))
        dst.write_bytes(out)
        report.pop("uncertain", None)
        print(json.dumps(report, indent=1, default=str)[:6000])
        print(f"wrote {dst}  (vault namespace {s.vault.namespace})")
    elif args.cmd == "policy":
        import os

        from .policy import PolicyError, load_policy

        src = args.file or os.environ.get("VEIL_POLICY") or None
        try:
            pol = load_policy(src)
        except PolicyError as e:
            print(f"INVALID {e.args[0].split(':', 1)[0]}")
            for prob in e.problems:
                print("  -", prob)
            sys.exit(1)
        d = pol.describe()
        if args.action == "show":
            print(json.dumps(d, indent=1, default=str))
        else:
            print(f"OK  policy '{pol.name}' ({pol.source})")
            print("    types: " + ", ".join(f"{t}={a}" for t, a in sorted(pol.actions.items())))
            print(f"    recognizers: {len(pol.recognizers)} ({len(pol.custom_recognizers)} custom: "
                  f"{', '.join(pol.custom_types) or '-'})")
            print(f"    column rules: {len(pol.column_rules)} · ner: {pol.ner.get('backend')} · "
                  f"review below {pol.review_threshold} · k={pol.k} {pol.ladder}")
            print("    dictionaries: " + ", ".join(f"{k}={len(v)}" for k, v in pol.dictionaries.items()))
        if args.test:
            import tempfile

            from .session import Session
            from .vault import Vault

            with tempfile.TemporaryDirectory() as d:
                s = Session(vault=Vault(Path(d) / "v.db"), policy=pol)
                r = s.redact_text(args.test)
                print("\n" + r.text)
                for e in r.entities:
                    print(f"    {e.token:<14} {e.type:<9} {e.confidence:.2f} {e.source}"
                          f"{' (review)' if e.uncertain else ''}{' - ' + e.note if e.note else ''}")
    elif args.cmd == "audit":
        from .guard import EgressGuard
        from .vault import VEIL_HOME, Vault

        logs = Path(args.logs or VEIL_HOME / "logs")
        guards: dict[str, EgressGuard] = {}
        n = bad = 0
        for f in sorted(logs.glob("*.jsonl")):
            for line in f.read_text().splitlines():
                d = json.loads(line)
                ns = d.get("vault_ns")
                if not ns:
                    continue
                g = guards.setdefault(ns, EgressGuard(Vault(namespace=ns)))
                n += 1
                hits = g.scan({k: d.get(k) for k in ("question", "payload", "response")})
                if hits:
                    bad += 1
                    print(f"LEAK {d['event_id']} {[(h['type'], h['token']) for h in hits]}")
        print(f"audited {n} events against their vaults: {bad} with raw PII")
        sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()

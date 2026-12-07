"""Veil SDK in four short acts, made to be run on camera.

    .venv/bin/python examples/sdk_demo.py            # press Enter between acts
    .venv/bin/python examples/sdk_demo.py --no-pause

Act 1  wrap an LLM client in one line: the API gets tokens, you get real names back
Act 2  @session.protect: the same protection for any function or agent framework
Act 3  the egress guard: a developer bug that would leak is stopped before the request leaves
Act 4  the analyst agent on a spreadsheet: the model writes pandas code, the code runs locally on tokens

With ANTHROPIC_API_KEY set, Acts 1 and 4 call Claude; with only GEMINI_API_KEY, they call Gemini.
Without a key, a stand-in model records exactly what it receives (clearly labelled), so the demo runs offline.
Uses a fresh vault in a temp folder so tokens start at _001 (pass --keep to use ~/.veil instead).
All data is synthetic.
"""
from __future__ import annotations

import os
import sys
import tempfile

if "--keep" not in sys.argv:
    os.environ["VEIL_HOME"] = tempfile.mkdtemp(prefix="veil-sdk-demo-")
os.environ.setdefault("VEIL_LOG_BACKEND", "sqlite")

import json  # noqa: E402
import re  # noqa: E402
from pathlib import Path  # noqa: E402

import veil  # noqa: E402
from veil.testing import ScriptedClaude, _msg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PAUSE = "--no-pause" not in sys.argv
HAS_CLAUDE = bool(os.environ.get("ANTHROPIC_API_KEY"))
HAS_GEMINI = bool(os.environ.get("GEMINI_API_KEY"))
MODEL = os.environ.get("VEIL_MODEL", "claude-opus-5-5")

B, DIM, GRN, RED, CYN, YEL, END = "\033[1m", "\033[2m", "\033[32m", "\033[31m", "\033[36m", "\033[33m", "\033[0m"
TOK = re.compile(r"\b[A-Z]+_\d{3}\b")


def act(n: int, title: str, line: str) -> None:
    if PAUSE and n > 1:
        input(f"\n{DIM}[Enter for act {n}]{END}")
    print(f"\n{B}{'─' * 72}\nAct {n}. {title}{END}\n{DIM}{line}{END}\n")


def show(label: str, text: str, colour: str = "") -> None:
    text = TOK.sub(lambda m: f"{YEL}{m.group()}{END}{colour}", text)
    print(f"{B}{label}{END}\n  {colour}{text.strip().replace(chr(10), chr(10) + '  ')}{END}\n")


class SpyModel:
    """Offline stand-in for Claude: records each request and replies using the tokens it was given."""

    def __init__(self):
        self.requests: list[dict] = []
        outer = self

        class _M:
            def create(self, **kw):
                outer.requests.append(json.loads(json.dumps(kw, default=str)))
                seen = TOK.findall(json.dumps(kw["messages"]))
                person = next((t for t in seen if t.startswith("PERSON")), "the customer")
                phone = next((t for t in seen if t.startswith("PHONE")), "their number")
                text = (f"Dear {person},\n\nThis is a reminder that your EMI is overdue. Please call us back on "
                        f"{phone} or reply to this message to set up a payment plan.\n\nRegards, Collections team")
                from anthropic.types import TextBlock
                return _msg([TextBlock(type="text", text=text, citations=None)], "end_turn", model="stand-in")

        self.messages = _M()


def main() -> None:
    from veil.adapters.http_chat import GEMINI_DEFAULT_MODEL
    gem_model = os.environ.get("VEIL_GEMINI_MODEL", GEMINI_DEFAULT_MODEL)
    who = f"Claude {MODEL}" if HAS_CLAUDE else f"Gemini {gem_model}" if HAS_GEMINI else "offline stand-in (no API key set)"
    print(f"{B}Veil SDK demo{END}  {DIM}model: {who}  · vault: {os.environ.get('VEIL_HOME', '~/.veil')}{END}")
    session = veil.Session()

    # ------------------------------------------------------------------ Act 1
    prompt = ("Draft a short, polite reminder to Ramesh Iyer (mobile 98765 43210, ramesh.iyer@example.com, "
              "PAN ABCPI1234K) about his overdue EMI. Ask him to call back.")
    if HAS_GEMINI and not HAS_CLAUDE:
        act(1, "Wrap any LLM client in one line", "client = veil.wrap_openai_compatible(veil.gemini_client(), session)")
        client = veil.wrap_openai_compatible(veil.gemini_client(), session)
        show("What the developer wrote", prompt)
        resp = client.chat.completions.create(model=gem_model, messages=[{"role": "user", "content": prompt}])
        reply = resp["choices"][0]["message"]["content"] or ""
    else:
        act(1, "Wrap any Claude client in one line", "client = veil.wrap_anthropic(Anthropic(), session)")
        if HAS_CLAUDE:
            from anthropic import Anthropic
            raw = Anthropic()
        else:
            raw = SpyModel()
        client = veil.wrap_anthropic(raw, session)
        show("What the developer wrote", prompt)
        resp = client.messages.create(model=MODEL, max_tokens=400, messages=[{"role": "user", "content": prompt}])
        reply = resp.content[0].text
    sent = client.last_request["messages"][-1]["content"]
    sent = sent if isinstance(sent, str) else " ".join(b.get("text", "") for b in sent)
    show("What the API actually received", sent, CYN)
    show("What the developer gets back", reply, GRN)

    # ------------------------------------------------------------------ Act 2
    act(2, "Any other agent or framework: one decorator", "@session.protect  — redact inputs, guard, re-hydrate output")

    @session.protect(model="my-agent")
    def my_agent(note: str) -> str:
        print(f"{B}Inside my_agent (this is what a LangChain chain / custom agent would see){END}\n"
              f"  {CYN}{TOK.sub(lambda m: f'{YEL}{m.group()}{END}{CYN}', note)}{END}\n")
        name = TOK.search(note).group()
        return f"Escalate {name}: second missed EMI, call before Friday."

    out = my_agent("Ramesh Iyer missed his EMI again; his wife Priya Iyer (98201 44321) says he is travelling.")
    show("Returned to the caller", out, GRN)

    # ------------------------------------------------------------------ Act 3
    act(3, "The egress guard does not trust the redactor",
        "A bug: a developer builds a request by hand and skips redaction. The guard still stops it.")
    buggy = {"model": MODEL, "messages": [{"role": "user", "content": "Call Mr. R. Iyer on +91-98765-43210 today"}]}
    show("Hand-built request about to be sent", buggy["messages"][0]["content"], RED)
    try:
        session.check_egress(buggy)
        print(f"{RED}sent (this should not happen){END}")
    except veil.LeakError as e:
        print(f"{B}{RED}LeakError: request blocked before leaving the process{END}")
        print(f"  {DIM}{e}{END}")
        print(f"  {DIM}Matched the phone written differently (+91, dashes): the guard compares digits, "
              f"and reports the token, never the value.{END}\n")

    # ------------------------------------------------------------------ Act 4
    act(4, "An analyst agent on a real spreadsheet",
        "Analyst.from_file('data/customers.xlsx').ask(...)  — the model writes code; the code runs here, on tokens")
    if HAS_CLAUDE:
        from veil.agent.analyst import Analyst
        a = Analyst.from_file(ROOT / "data/customers.xlsx", session=session, model=MODEL)
        who = f"Claude {MODEL}"
    elif HAS_GEMINI:
        from veil.agent.analyst import ChatAnalyst
        a = ChatAnalyst.from_file(ROOT / "data/customers.xlsx", session=session)
        who = f"Gemini {a.model}"
    else:
        from veil.agent.analyst import Analyst
        a = Analyst.from_file(ROOT / "data/customers.xlsx", session=session, client=ScriptedClaude())
        who = "simulated analyst (scripted; mangles tokens on purpose)"
    plans = a.report.get("columns", [])
    kinds = {}
    for p in plans:
        kinds.setdefault(p.get("kind"), []).append(p.get("column"))
    print(f"{B}Column plan for {len(a.df)} rows{END} {DIM}(decided locally, before anything is sent){END}")
    for k in ("tokenise", "generalise", "scan", "keep", "keep-scan"):
        if kinds.get(k):
            print(f"  {k:10} {', '.join(kinds[k])}")
    print(f"\n{DIM}Asking {who}…{END}\n")
    res = a.ask("Who are the top 3 customers by overdue amount, and how do we contact them?")
    if res.tool_runs:
        show("Code the model wrote (ran locally, on the tokenised table)", res.tool_runs[0].get("code", ""), CYN)
        show("What that code printed (tokens only; this is what went back to the model)",
             str(res.tool_runs[0].get("output", ""))[:600], CYN)
    show("Answer the model gave (tokens, some mangled)", res.answer_tokenised, CYN)
    show("Answer the user sees", res.answer, GRN)
    if res.unknown_tokens:
        print(f"  {YEL}Left as is, flagged: {', '.join(res.unknown_tokens)} (the model invented it; Veil never guesses){END}\n")
    if res.files or res.charts:
        print(f"{B}Files{END} {DIM}(re-hydrated, real names){END}: " + ", ".join(f["name"] for f in res.files + res.charts)
              + f"\n  {DIM}{Path(res.files[0]['user']).parent if res.files else ''}{END}")

    tokens_out = sum(len(TOK.findall(json.dumps(p, default=str))) for p in session.outbound)
    print(f"\n{B}{GRN}Done.{END} {len(session.outbound)} requests left this process, {tokens_out} tokens in them, "
          f"0 raw values (every one passed the egress guard).")
    a.close()


if __name__ == "__main__":
    main()

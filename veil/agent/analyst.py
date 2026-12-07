"""Example agent built on the Veil SDK: a data analyst with a local pandas sandbox.

    from veil.agent import Analyst
    a = Analyst.from_file("data/customers.xlsx")
    r = a.ask("Who are the top 3 customers by overdue amount, and how do we contact them?")
    print(r.answer)            # real names / phones
    print(r.answer_tokenised)  # exactly what the model wrote
    print(r.payloads)          # exactly what left the machine

Claude sees only: the schema, five tokenised sample rows, the question, and the
(tokenised) printed output of code it chose to run. The full dataset never leaves
the machine; the code runs locally against the tokenised DataFrame.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

import pandas as pd

from ..adapters.anthropic import wrap_anthropic
from ..files import read_table
from ..session import Session

DEFAULT_MODEL = os.environ.get("VEIL_MODEL", "claude-opus-5-5")

SYSTEM = """You are a meticulous data analyst working behind a privacy proxy called Veil.

A pandas DataFrame `df` is preloaded in a Python sandbox you control through the `run_python` tool.
Personal identifiers in the data were replaced by opaque, consistent tokens of the form TYPE_NNN,
e.g. PERSON_017, PHONE_004, EMAIL_022, ADDRESS_009, CUSTID_031. The same real value always has the
same token, so group, count, join and sort on tokens exactly as you would on real values.

Rules:
- Compute every number with run_python; never estimate figures in your head.
- When your answer refers to a person, phone, email, address or ID, write its token exactly as it appears
  in the data (e.g. PERSON_017). The user's screen replaces tokens with the real values automatically.
- Never invent a token, never alter a token's spelling, and never try to infer anyone's real identity.
- Some fields were generalised for privacy (e.g. DOB -> age_band, pincode -> 3-digit prefix). Say so if it
  limits an answer.
- For charts: build with matplotlib, then call save_chart("short_name"). For files the user asked for:
  save_file(dataframe_or_text, "name.csv" | "name.xlsx"). Mention saved charts/files in the answer.
- Amounts are in INR. Lakh notation (₹4.2L) is welcome for large amounts.
- Final answer: concise markdown. Lead with the direct answer, then a small table if useful."""

TOOLS = [{
    "name": "run_python",
    "description": "Execute Python in a persistent local sandbox. `df` (pandas DataFrame), `pd`, `np`, `plt`, "
                   "`save_chart(name)` and `save_file(obj, name)` are available. Printed output and the value of a "
                   "final expression are returned. Variables persist between calls. No network access.",
    "input_schema": {
        "type": "object",
        "properties": {"code": {"type": "string", "description": "Python code to run"}},
        "required": ["code"],
        "additionalProperties": False,
    },
    "strict": True,
}]


@dataclass
class AnalysisResult:
    question: str
    answer: str
    answer_tokenised: str
    payloads: list = field(default_factory=list)
    tool_runs: list = field(default_factory=list)
    charts: list = field(default_factory=list)
    files: list = field(default_factory=list)
    unknown_tokens: list = field(default_factory=list)
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    latency_ms: int = 0
    stop_reason: str | None = None

    def to_dict(self):
        return asdict(self)


class Sandbox:
    def __init__(self, df_tok: pd.DataFrame, out_dir: Path, token_map: dict):
        self.out = out_dir
        (out_dir / "agent").mkdir(parents=True, exist_ok=True)
        (out_dir / "user").mkdir(parents=True, exist_ok=True)
        self.data = out_dir / "data_tokenised.pkl"
        df_tok.to_pickle(self.data)
        self._token_map = token_map
        self._start()

    def _start(self):
        worker = Path(__file__).with_name("sandbox_worker.py")
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(worker)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, cwd=self.out, bufsize=1,
        )
        init = {"veil_path": str(Path(__file__).resolve().parents[2]), "out_dir": str(self.out),
                "data": str(self.data), "token_map": self._token_map}
        self.proc.stdin.write(json.dumps(init) + "\n")
        self.proc.stdin.flush()
        self._q: queue.Queue = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.proc.stdout:
            self._q.put(line)

    def run(self, code: str, timeout: float = 90) -> dict:
        self.proc.stdin.write(json.dumps({"code": code}) + "\n")
        self.proc.stdin.flush()
        try:
            return json.loads(self._q.get(timeout=timeout))
        except queue.Empty:
            self.proc.kill()
            self._start()
            return {"ok": False, "output": f"Timed out after {timeout}s; sandbox restarted (variables lost).",
                    "charts": [], "files": []}

    def close(self):
        try:
            self.proc.kill()
        except Exception:
            pass


class Analyst:
    def __init__(self, session: Session | None = None, client=None, model: str = DEFAULT_MODEL,
                 out_dir: str | Path | None = None, effort: str = "high", max_steps: int = 14,
                 use_fallbacks: bool = True):
        self.session = session or Session()
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.client = wrap_anthropic(client, self.session, token_space_tools={"run_python"})
        self.model, self.effort, self.max_steps = model, effort, max_steps
        self.use_fallbacks = use_fallbacks
        self.out = Path(out_dir or tempfile.mkdtemp(prefix="veil-analysis-"))
        self.messages: list = []
        self.df = self.df_tok = None
        self.report: dict = {}
        self.filename = None
        self.sandbox: Sandbox | None = None

    # ------------------------------------------------------------------ data
    @classmethod
    def from_file(cls, path: str | Path, **kw) -> "Analyst":
        a = cls(**kw)
        p = Path(path)
        a.load(p.read_bytes(), p.name)
        return a

    def load(self, data: bytes, filename: str) -> dict:
        self.df = read_table(data, filename)
        self.filename = filename
        self.df_tok, self.report = self.session.redact_dataframe(self.df)
        if self.sandbox:
            self.sandbox.close()
        self.sandbox = Sandbox(self.df_tok, self.out, self.session.vault.mapping())
        self.messages = []
        return self.report

    def _context(self) -> str:
        plans = {c["column"]: c for c in self.report["columns"]}
        lines = []
        for col in self.df_tok.columns:
            p = plans.get(col)
            note = ""
            if p and p["kind"] == "tokenise":
                note = f"tokenised {p['pii_type']}"
            elif p and p["kind"] == "generalise":
                note = p["reason"]
            elif p and p["kind"] == "scan":
                note = "free text; PII inside replaced by tokens"
            elif col not in plans:
                note = "derived column"
            lines.append(f"- {col} ({self.df_tok[col].dtype}){': ' + note if note else ''}")
        k = self.report.get("k_anonymity", {})
        sample = self.df_tok.head(5).to_csv(index=False)
        return (
            f"Dataset `{self.session.redact_text(self.filename or 'data', use_ner=False).text}`: "
            f"{len(self.df_tok)} rows x {len(self.df_tok.columns)} columns.\n"
            f"Columns:\n" + "\n".join(lines) +
            (f"\nRe-identification controls applied: {'; '.join(k['actions'])}" if k.get("actions") else "") +
            f"\n\nFirst 5 rows (CSV):\n{sample}"
        )

    # ------------------------------------------------------------------ agent loop
    def _run_tool(self, code: str, res: "AnalysisResult") -> tuple[str, bool]:
        """Run model-written code in the local sandbox (on tokenised data); collect charts and files."""
        r = self.sandbox.run(code)
        res.tool_runs.append({"code": code, "output": r["output"], "ok": r["ok"]})
        for c in r["charts"]:
            res.charts.append({"name": c, "user": str(self.out / "user" / c), "agent": str(self.out / "agent" / c)})
        for f in r["files"]:
            dst = self.out / "user" / f
            self.session.rehydrator.file(self.out / "agent" / f, dst)
            res.files.append({"name": f, "user": str(dst), "agent": str(self.out / "agent" / f)})
        return r["output"] or "(no output)", r["ok"]

    def _finish(self, res: "AnalysisResult", answer_tokenised: str, n_out: int, t0: float) -> "AnalysisResult":
        res.answer_tokenised = answer_tokenised
        rh = self.session.rehydrate_text(answer_tokenised)
        res.answer = rh.text
        res.unknown_tokens = rh.unknown_tokens
        res.payloads = self.session.outbound[n_out:]
        from ..audit import cost_usd

        res.cost_usd = cost_usd(res.model, res.input_tokens, res.output_tokens)
        res.latency_ms = int((time.time() - t0) * 1000)
        return res

    def _create(self, **kw):
        if self.use_fallbacks:
            try:
                return self.client.messages.create(
                    **kw, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            except Exception as e:  # account/platform without the beta: retry plain
                if "fallback" not in str(e).lower() and "beta" not in str(e).lower():
                    raise
                self.use_fallbacks = False
        return self.client.messages.create(**kw)

    def ask(self, question: str) -> AnalysisResult:
        t0 = time.time()
        n_out = len(self.session.outbound)
        content = question if self.messages else f"{self._context()}\n\nQuestion: {question}"
        self.messages.append({"role": "user", "content": content})
        res = AnalysisResult(question=question, answer="", answer_tokenised="", model=self.model)
        resp = None
        for _ in range(self.max_steps):
            resp = self._create(
                model=self.model, max_tokens=16000, system=SYSTEM, tools=TOOLS, messages=self.messages,
                thinking={"type": "adaptive"}, output_config={"effort": self.effort},
            )
            usage = getattr(resp, "usage", None)
            res.input_tokens += getattr(usage, "input_tokens", 0) or 0
            res.output_tokens += getattr(usage, "output_tokens", 0) or 0
            res.model = getattr(resp, "model", self.model)
            self.messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason == "tool_use":
                results = []
                for b in resp.content:
                    if b.type != "tool_use":
                        continue
                    code = (b.input or {}).get("code", "") if isinstance(b.input, dict) else ""
                    output, ok = self._run_tool(code, res)
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": output, "is_error": not ok})
                self.messages.append({"role": "user", "content": results})
                continue
            if resp.stop_reason == "pause_turn":
                continue
            break
        res.stop_reason = getattr(resp, "stop_reason", None)
        texts = [b.text for b in (resp.content if resp else []) if b.type == "text"]
        res.answer = "\n\n".join(texts).strip()
        if res.stop_reason == "refusal":
            res.answer = res.answer or "The model declined this request."
        orig = self.client._originals
        tok_texts = []
        for b in (resp.content if resp else []):
            if b.type == "text":
                d = orig.get(json.dumps(b.model_dump(exclude_none=True), sort_keys=True, ensure_ascii=False,
                                        default=str))
                tok_texts.append(d["text"] if d else b.text)
        res.answer_tokenised = "\n\n".join(tok_texts).strip()
        res.unknown_tokens = self.session.rehydrate_text(res.answer_tokenised).unknown_tokens
        res.payloads = self.session.outbound[n_out:]
        from ..audit import cost_usd

        res.cost_usd = cost_usd(res.model, res.input_tokens, res.output_tokens)
        res.latency_ms = int((time.time() - t0) * 1000)
        return res

    def close(self):
        if self.sandbox:
            self.sandbox.close()


# ============================================================================ OpenAI-compatible providers
CHAT_TOOLS = [{"type": "function", "function": {
    "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in TOOLS]


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None and k != "index"}


class ChatAnalyst(Analyst):
    """The same analyst on any OpenAI-compatible chat API (Gemini, OpenAI, Ollama, vLLM...).

        from veil.adapters.http_chat import gemini_client
        a = ChatAnalyst.from_file("data/customers.xlsx", client=gemini_client(), model="gemini-3.5-flash-lite")

    Data handling is identical: the model gets the schema + 5 tokenised rows, its code runs locally on the
    tokenised table, and every request goes through `wrap_openai_compatible` (redact, guard, log).
    """

    def __init__(self, session: Session | None = None, client=None, model: str | None = None,
                 out_dir: str | Path | None = None, max_steps: int = 14, reasoning_effort: str | None = None):
        from ..adapters.http_chat import GEMINI_DEFAULT_MODEL, gemini_client
        from ..adapters.openai_compat import wrap_openai_compatible

        self.session = session or Session()
        self.client = wrap_openai_compatible(client or gemini_client(), self.session, token_space_tools={"run_python"})
        self.model = model or os.environ.get("VEIL_GEMINI_MODEL", GEMINI_DEFAULT_MODEL)
        self.max_steps, self.reasoning_effort = max_steps, reasoning_effort
        self.out = Path(out_dir or tempfile.mkdtemp(prefix="veil-analysis-"))
        self.messages: list = []
        self.df = self.df_tok = None
        self.report: dict = {}
        self.filename = None
        self.sandbox: Sandbox | None = None

    def ask(self, question: str) -> AnalysisResult:
        t0 = time.time()
        n_out = len(self.session.outbound)
        if not self.messages:
            self.messages = [{"role": "system", "content": SYSTEM},
                             {"role": "user", "content": f"{self._context()}\n\nQuestion: {question}"}]
        else:
            self.messages.append({"role": "user", "content": question})
        res = AnalysisResult(question=question, answer="", answer_tokenised="", model=self.model)
        final = ""
        for _ in range(self.max_steps):
            kw = {"model": self.model, "messages": self.messages, "tools": CHAT_TOOLS, "max_tokens": 16000}
            if self.reasoning_effort:
                kw["reasoning_effort"] = self.reasoning_effort
            raw = self.client.chat.completions.create(**kw)
            usage = raw.get("usage") or {}
            res.input_tokens += usage.get("prompt_tokens") or 0
            res.output_tokens += usage.get("completion_tokens") or 0
            res.model = raw.get("model") or self.model
            choice = (raw.get("choices") or [{}])[0]
            res.stop_reason = choice.get("finish_reason")
            m = self.client.last_message_tokenised  # exactly what the model wrote: tokens, not real values
            calls = m.get("tool_calls") or []
            hist = {"role": "assistant", "content": m.get("content")}
            if calls:
                hist["tool_calls"] = [_clean(tc) for tc in calls]
            if m.get("extra_content"):
                hist["extra_content"] = m["extra_content"]
            self.messages.append(hist)
            if not calls:
                final = m.get("content") or ""
                break
            for tc in calls:
                try:
                    code = json.loads(tc["function"].get("arguments") or "{}").get("code", "")
                except ValueError:
                    code = ""
                if tc["function"].get("name") != "run_python" or not code:
                    output, ok = "Unknown tool or missing `code` argument.", False
                else:
                    output, ok = self._run_tool(code, res)
                self.messages.append({"role": "tool", "tool_call_id": tc.get("id"), "name": "run_python",
                                      "content": output if ok else f"ERROR: {output}"})
        if not final:
            final = ("The model stopped before giving a final answer." if res.stop_reason != "length"
                     else "The model ran out of output tokens before finishing.")
        return self._finish(res, final.strip(), n_out, t0)


def make_analyst(provider: str = "auto", **kw) -> Analyst:
    """provider: 'anthropic', 'gemini', or 'auto' (first configured key: ANTHROPIC_API_KEY, then GEMINI_API_KEY)."""
    provider = resolve_provider(provider)
    if provider == "gemini":
        return ChatAnalyst(**kw)
    return Analyst(**kw)


def resolve_provider(provider: str = "auto") -> str | None:
    """'anthropic' | 'gemini' | None (no key configured)."""
    from ..adapters.http_chat import gemini_api_key

    provider = (provider or "auto").lower()
    if provider == "auto":
        provider = os.environ.get("VEIL_PROVIDER", "auto").lower()
    has_anthropic = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    if provider == "anthropic":
        return "anthropic" if has_anthropic else None
    if provider == "gemini":
        return "gemini" if gemini_api_key() else None
    if has_anthropic:
        return "anthropic"
    return "gemini" if gemini_api_key() else None

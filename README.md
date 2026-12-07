# Veil — ask AI about your customer data without showing it a single customer

Veil sits between a person and any AI agent. It finds PII in spreadsheets, documents and typed text, swaps it for
consistent tokens (`PERSON_017`, `PHONE_004`), keeps the real values in an encrypted local vault, lets the agent
work only on the tokenised data, and puts real values back into the answer — text, tables, charts and files.

It ships in two forms built on one engine:

| Form | For | Where |
|---|---|---|
| **Python SDK** | developers wrapping any LLM / agent call, tool calls included | `veil/` (`wrap_anthropic`, `wrap_openai_compatible`, `@session.protect`, `Analyst` agent) |
| **Chrome extension** | analysts using ChatGPT or Claude (claude.ai) in the browser | `extension/` (+ the local companion `veil serve`) |

> All data in this repo is synthetic (`data/generate_dataset.py`). No real personal data is used anywhere.

## Quick start (one command)

```bash
make setup        # venv, deps, spaCy model, sample data, extension bundle
make serve        # http://127.0.0.1:8765  — landing, /demo (three views), /logs (log viewer)
```

Requires Python 3.11+ (uses `uv` if present). Without OpenSearch running, logs go to a built-in SQLite FTS5 store,
so the product works with nothing else installed.

Real model, either one, set before `make serve`:

* Claude: `export ANTHROPIC_API_KEY=...` (model `claude-opus-5-5`, change with `VEIL_MODEL`).
* Gemini, free key from https://aistudio.google.com/apikey: `export GEMINI_API_KEY=...` (model `gemini-3.5-flash-lite`,
  change with `VEIL_GEMINI_MODEL`). Uses Gemini's OpenAI-compatible endpoint; no extra package needed.

If both are set Claude is used; `VEIL_PROVIDER=gemini` forces Gemini. Without a key the demo runs a clearly-labelled
**simulated** agent that deliberately misbehaves (mangles tokens, invents `PERSON_999`) to show re-hydration and its
warnings. Only tokens ever reach either provider.

## The three views

Open `http://127.0.0.1:8765/demo`, load the sample (`data/customers.xlsx`) and ask e.g.
*"Who are the top 3 customers by overdue amount, and how do we contact them?"*

1. **What you see** — the re-hydrated answer, chart and downloadable file with real names.
2. **What the agent saw** — the exact tokenised payload (and the code it ran on the tokenised table).
3. **Redaction details** — every detection, its type, confidence and reason; column plan; k-anonymity; uncertain items.

From a terminal: `make demo-cli` (or `veil ask data/customers.xlsx "question" --show-payload [--provider gemini|anthropic] [--simulated]`).

In the extension, the side panel shows the same three views per chat turn.

## Chrome extension

```bash
make extension    # builds extension/inject.bundle.js and dist/veil-extension.zip
```

Chrome → `chrome://extensions` → Developer mode → **Load unpacked** → select `extension/`.
No build needed: a prebuilt `veil-extension.zip` is attached to the
[latest GitHub release](https://github.com/shrey14001/veil/releases/latest). Unzip it and choose the unzipped folder in **Load unpacked**. Keep `make serve` running
(the extension fails closed: if the companion is offline nothing is sent).

Works on **chatgpt.com** and **claude.ai** out of the box (load the extension, keep `make serve` running).
Covered paths on both: typed text, paste (text and files), file picker, drag-and-drop, edit/regenerate (network
backstop), streamed replies re-hydrated in place, copy button and downloads re-hydrated, review sheet for uncertain
detections, independent `webRequest` audit of everything sent.

On claude.ai Veil also covers text files Claude reads in the browser and sends inline
(`attachments[].extracted_content`), multipart `FormData` uploads, and the rich-text copy button (`clipboard.write`).

Tested end-to-end with Playwright against **MockChat** (`tests/mockchat/`) and **MockClaude** (`tests/mockclaude/`),
local stand-ins that mirror each site's page structure and request shapes and record every byte they receive. Selectors
were checked against the live sites in Dec 2026, but CI does not run against the live sites: when a site changes its
page, update its adapter in `extension/sites.js`.

## SDK

```python
import veil
from anthropic import Anthropic

session = veil.Session()                                   # vault at ~/.veil (Fernet-encrypted)
client = veil.wrap_anthropic(Anthropic(), session)

resp = client.messages.create(
    model="claude-opus-5-5", max_tokens=2000,
    messages=[{"role": "user", "content": "Draft a reminder to Ramesh Iyer (98765 43210) about his EMI."}],
)
print(resp.content[0].text)    # real name back; the API only ever saw PERSON_001 / PHONE_001
```

See it end to end: `make demo-sdk` (four short acts: wrap a client, `@session.protect`, the egress guard
blocking a leak, the analyst agent on the sample spreadsheet; runs offline, or on Claude/Gemini when a key is set).

* Tool calls: `tool_use` inputs are re-hydrated for your local tools, tool results are redacted on the way back.
  Tools that compute on tokenised data go in `token_space_tools={"run_python"}`.
* OpenAI-style APIs (OpenAI, Gemini, Ollama, vLLM): `veil.wrap_openai_compatible(client, session)`. For Gemini
  without extra packages: `veil.wrap_openai_compatible(veil.gemini_client(), session)` then
  `client.chat.completions.create(model="gemini-3.5-flash-lite", messages=[...])`.
* Any other provider: decorate any function:

```python
@session.protect          # redacts str/dict/list args, guards egress, re-hydrates the return value
def call_my_agent(prompt: str) -> str: ...
```

* Dataframes and files: `session.redact_dataframe(df)`, `session.redact_file("x.xlsx")`, `session.rehydrate(obj)`,
  `session.stream(chunks)`; `veil redact data/customers.xlsx -o out.xlsx` from the CLI.
* Example agent: `veil/agent/analyst.py` — the model writes pandas code that runs in a **local** sandbox on the
  tokenised table (`Analyst.from_file("data/customers.xlsx").ask("...")` for Claude, `ChatAnalyst` for Gemini or any
  OpenAI-compatible API).

Leaks raise `veil.LeakError` before the request leaves the process.

## Tests

```bash
make test         # 102 unit, leakage, policy and Gemini-path tests, no network or key needed
make test-e2e     # 20 Playwright tests: extension on MockChat + MockClaude (run `.venv/bin/python -m playwright install chromium` once)
make leak-test    # just the proofs that no raw PII leaves the boundary
```

Session logs of everything sent to the agent, audited for leaks: [docs/session-logs/](docs/session-logs/).

The leakage suite plants every value in `data/ground_truth.json` (544 values, 12 types) and asserts that none of
them — in any normalised form — appears in any request the model/site receives, in any log, or in the vault DB.

## Session logs and search

Every model call / chat turn is logged (tokenised only, guard-checked) to OpenSearch (`veil-logs-YYYY.wWW` weekly
indices, template + ISM retention in `logsearch/`) or the SQLite fallback. Viewer: `http://127.0.0.1:8765/logs`
— filters, free-text search, session replay, and on the vault-owning machine "Show real values".

Benchmark (1M events, OpenSearch vs Postgres `LIKE`/`ILIKE` baseline, p50/p95 + ingest throughput):

```bash
make up           # OpenSearch + Postgres via docker compose (or use local installs; VEIL_PG_DSN / VEIL_OPENSEARCH_URL)
make bench        # writes docs/benchmark.md and logsearch/benchmark_results.json
```

Results: [docs/benchmark.md](docs/benchmark.md).

## Redaction policy (no code changes needed)

What Veil detects and what it does with each type is a YAML policy, not code:
[`veil/policies/default.yaml`](veil/policies/default.yaml) is the built-in one, and an organisation file is merged over it.

```bash
veil policy check examples/acme-policy.yaml --test "EMP-104233 approved GSTIN 27AAPFU0939F1ZV"
VEIL_POLICY=examples/acme-policy.yaml make serve      # extension companion + demo use it
```
```python
session = veil.Session(policy="examples/acme-policy.yaml")
```

A policy sets: per-type action (`tokenise` / `generalise` / `keep`), custom identifiers (regex + context words +
named validator such as `verhoeff`, `luhn`, `mod97`, `gstin`), term lists with fuzzy matching, ignore terms/patterns,
spreadsheet column rules, generalisation (age-band width, pincode digits), k-anonymity target and ladder, word lists,
the NER backend (`spacy`, `gliner`, `none`) and the review threshold. Policies are validated up front
(`PolicyError` lists every problem, including regexes that backtrack catastrophically), and policy regexes run with a
match timeout. Custom types get their own tokens (`EMPID_001`) and re-hydrate in the SDK, the demo and the extension.

## Extending

* **Another chat site**: add an adapter to `extension/sites.js` (composer/send/message selectors, request body shape),
  add the host to `manifest.json`, run `make extension`. The service worker reads the same adapters, so the network
  audit and download re-hydration pick the new site up with no other change. The claude.ai adapter is a worked example.
* **Another LLM SDK**: OpenAI-compatible APIs work as they are (`wrap_openai_compatible`; Gemini was added this way:
  `adapters/http_chat.py` + `ChatAnalyst`). Others: copy `veil/adapters/openai_compat.py` or use `@session.protect`.
* **Another PII type**: add it to a policy file under `custom:` (see `examples/acme-policy.yaml`). Only logic that a
  pattern + validator + context cannot express needs code: subclass `PatternRecognizer` in `veil/recognizers.py`,
  or register a validator (`veil.validators.register_validator`) or an NER backend (`veil.ner.register_ner_backend`).

## Repository map

| Path | What |
|---|---|
| `veil/policy.py`, `veil/policies/` | redaction policy: loader/validator, default policy, word lists |
| `veil/recognizers.py`, `validators.py`, `names.py`, `ner.py` | detection: recognizer classes, named checksums, name heuristics, pluggable NER |
| `veil/redactor.py`, `vault.py` | consistent tokenisation, variant linking, encrypted vault |
| `veil/tabular.py` | column policy, generalisation, k-anonymity |
| `veil/rehydrate.py`, `guard.py` | re-hydration (text/stream/tables/files/charts), egress guard |
| `veil/adapters/`, `veil/agent/` | SDK wrappers, example analyst agent + sandbox |
| `veil/server/` | local service: companion API, demo, log viewer, landing page |
| `veil/logstore.py`, `logsearch/` | log storage, OpenSearch template/ISM, benchmark |
| `extension/` | Chrome MV3 extension |
| `data/` | synthetic tricky dataset + ground truth ([TRICKY_CASES.md](data/TRICKY_CASES.md)) |
| `docs/` | [design note](docs/design-note.md), [benchmark](docs/benchmark.md), [product](docs/product.md) |
| `landing/` | static landing page (`make landing`) |

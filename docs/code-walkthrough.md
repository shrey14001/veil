# Veil — code walkthrough (interview script)

## 0. The 30-second pitch

> "People want to ask AI about spreadsheets full of customer data. Veil sits in between: it finds the PII, swaps it
> for consistent tokens like `PERSON_017`, keeps the real values in an encrypted vault on the user's machine, lets the
> AI work only on tokens, and puts the real values back into the answer — text, tables, charts and files.
> One Python engine, two front doors: an SDK for developers and a Chrome extension for ChatGPT users.
> And a guard that doesn't trust the redactor re-checks every byte that leaves."

## 1. The layers (draw this first)

```
 Front doors        extension/ (Chrome MV3)          veil/adapters/ + veil/agent/ (SDK)
                          │  HTTP to 127.0.0.1             │  in-process
 Local service      veil/server/app.py (FastAPI) ─────────┤
                                                           ▼
 Orchestrator       veil/session.py  — Session: one object that wires everything
                          │
 Policy             policy.py + policies/default.yaml          (what to detect, what to do: data, not code)
 Engine             redactor.py ── recognizers.py / names.py   (detect; validators.py, ner.py plug in)
                    tabular.py                                 (spreadsheet policy)
                    vault.py                                   (token ⇄ real value, encrypted)
                    guard.py                                   (egress check)
                    rehydrate.py                               (tokens → real values)
                          │
 Observability      audit.py (log events) → logstore.py (OpenSearch | SQLite) → /logs viewer
```

**The key idea to say out loud:** everything funnels through `Session`. The SDK and the extension are thin; they never
implement redaction themselves, so both get identical behaviour and the same tests cover both.

## 2. Components, one by one

| Component | File | Responsibility | Key functions | Why it's designed this way |
|---|---|---|---|---|
| Entities | `veil/entities.py` | Data types: `Entity`, `RedactionResult`, `RehydrationResult`, `LeakError`, token types | — | One vocabulary for every layer |
| Policy | `veil/policy.py`, `veil/policies/default.yaml` | Loads + validates the YAML policy; builds the recognizer list | `load_policy`, `get_policy`, `Policy.describe` | Types, actions, custom IDs, column rules, word lists, thresholds are data an admin edits; validated up front with every problem reported |
| Recognisers | `veil/recognizers.py` | `Recognizer` → `PatternRecognizer` (patterns + context + named validator) → built-ins with extra logic (Aadhaar, Card, Phone, Address); `DictionaryRecognizer` (exact/fuzzy terms) | `analyze`, `find_patterns`, `normalize` | Same shape as Presidio/Phileas filters; checksums cut false positives; normalisation makes `+91-98765-43210` == `098765 43210` |
| Validators | `veil/validators.py` | Named checksums: verhoeff, luhn, mod97, gstin, pan/ifsc structure | `register_validator` | Policy files reference them by name |
| NER backends | `veil/ner.py` | spaCy / GLiNER / none behind one interface | `register_ner_backend` | Swap the name model without touching detection code |
| Names | `veil/names.py` | Free-text person detection; name similarity | `detect_people` (honorifics, cue words, given-name dictionary, NER backend), `compatible` | Names have no pattern, so several weak signals each with a confidence; word lists come from the policy |
| Vault | `veil/vault.py` | Token ⇄ value store | `lookup`, `create`, `add_alias`, `value`, `mapping` | SQLite, values Fernet-encrypted, lookups by HMAC(namespace, type, normalised value) → no plaintext on disk, consistent tokens, namespaces isolate datasets |
| Redactor | `veil/redactor.py` | Turns text into tokenised text | `detect`, `redact_text`, `register`, `_link_person` | Resolves overlaps (highest confidence, longest span wins); registers strong IDs first so names can link to them |
| Tabular | `veil/tabular.py` | Spreadsheet policy | `profile` (column → type), `redact_dataframe`, `_k_anonymity` | Tokenise identifiers, generalise DOB/age/pincode, keep analytical columns, scan free-text cells, measure re-identification risk |
| Guard | `veil/guard.py` | Last check before anything leaves | `EgressGuard.scan`, `check` | Independent of detection: searches the outgoing payload for every real value already in the vault. Defence in depth |
| Rehydrator | `veil/rehydrate.py` | Tokens → real values everywhere | `text`, `obj`, `dataframe`, `file_bytes`, `figure`, `StreamRehydrator.feed/flush` | Lenient matching for mangled tokens; invented tokens reported, never guessed; streams hold back partial tokens |
| Session | `veil/session.py` | Facade wiring vault + redactor + guard + rehydrator + logger | `redact_text`, `redact`, `redact_file`, `rehydrate`, `stream`, `check_egress`, `log`, `protect` | One object = one boundary; the only API the front doors use |
| Audit | `veil/audit.py` | Builds log events (tokens, cost, latency, PII counts, guard verdict); sinks | `build_event`, `SessionLogger` | Logs are guard-checked too — a log is just another egress path |
| Log store | `veil/logstore.py` | Index + search | `OpenSearchStore`, `SqliteStore`, `get_store` | Same interface for both; weekly indices + ISM retention; SQLite so it works with zero setup |
| Anthropic adapter | `veil/adapters/anthropic.py` | Drop-in wrapper for `client.messages.create` / `stream_text` | `redact_request`, `rehydrate_response` | Covers system, text, tool_use, tool_result; keeps history byte-identical |
| OpenAI-compatible adapter | `veil/adapters/openai_compat.py` | Same for `chat.completions` | — | Shows the pattern is provider-agnostic |
| Analyst agent | `veil/agent/analyst.py` + `sandbox_worker.py` | Example agent: Claude writes pandas, it runs **locally** on the tokenised table | `Analyst.ask`, `Sandbox.run` | Model never receives the dataset — only schema + 5 tokenised rows; any question works |
| Local service | `veil/server/app.py` | Companion API for the extension (`/v1/*`), demo (`/api/demo/*`), logs (`/api/logs/*`), pages | `redact`, `redact_file`, `guard`, `token_values`, `ext_log` | Binds to 127.0.0.1 only, checks Host/Origin, so a web page can't use it |
| Extension — content script | `extension/content.js` | Intercepts typed/paste/picker/drop, review sheet, re-hydrates the page | `interceptSend`, `redactWithReview`, `processFiles`, `review`, `scan`/`rewrite` | Capture-phase listeners run before the site's own handlers; review sheet is a closed shadow root accepting only trusted events |
| Extension — page script | `extension/inject.js` (bundled with `sites.js`) | Backstop inside the page: wraps `fetch`/XHR | `guardBody`, `uploadAllowed` | Catches paths that skip the composer (edit, regenerate); blocks uploads Veil didn't produce |
| Extension — service worker | `extension/background.js` | Talks to the companion; independent `webRequest` audit; downloads | `handle`, `auditBody`, downloads listener | Page JS can't tamper with `webRequest`, so this is the proof layer |
| Site adapters | `extension/sites.js` | Selectors + request shapes per chat site | `veilDetectSite` | New site = one entry |

## 3. Flow A — SDK call (`wrap_anthropic`)

```python
client = veil.wrap_anthropic(Anthropic(), session)
client.messages.create(model=..., messages=[{"role": "user", "content": "Remind Ramesh Iyer (98765 43210)"}])
```

1. **`redact_request`** walks the request: system prompt, every text block, `tool_use` inputs, `tool_result` contents.
   Each string goes to `Session.redact_text` → `Redactor.redact_text`:
   1. `detect` — candidates from known vault values, `find_patterns`, `detect_people`; overlaps resolved.
   2. Register non-person entities first (phone → `PHONE_001`), collecting "strong" tokens.
   3. Register persons with those strong tokens as context → `_link_person` can link "R. Iyer" to the same customer.
   4. `register` → `Vault.lookup` (HMAC of normalised value) → existing token, or `create` a new one.
   5. Splice tokens into the text right-to-left (offsets stay valid).
2. **`check_egress`** — `EgressGuard` serialises the exact request and searches it for every vault value/alias.
   Hit → `LeakError`, nothing sent, a `blocked` event logged.
3. **Real API call** with the tokenised request. Anthropic sees `Remind PERSON_001 (PHONE_001)`.
4. **`rehydrate_response`** — text blocks → real values; `tool_use` inputs → real values (unless the tool is a
   "token-space" tool like the sandbox); invented tokens collected in `last_unknown_tokens`.
5. **History fidelity** — re-hydrated block ↦ original tokenised block saved, so when the caller appends the reply
   to `messages`, the next request sends the exact original back.
6. **Log** — `Session.log` → `audit.build_event` → guard-check → `logstore`.

## 4. Flow B — "Ask a question about this spreadsheet" (Analyst agent / demo)

1. `Analyst.load(bytes, filename)` → `files.read_table` → `tabular.profile` decides each column's treatment →
   `redact_dataframe`:
   - identifier columns tokenised (consistent with free text),
   - DOB → age band, pincode → 3-digit prefix, city derived from address,
   - notes columns scanned cell by cell,
   - `_k_anonymity` ladder (suppress pincode → widen age band), result reported.
2. A persistent `Sandbox` subprocess (`python -I`, network disabled) is started with the **tokenised** DataFrame.
3. `Analyst.ask(question)` → Claude gets the schema + 5 tokenised sample rows + the question, through the wrapped
   client (so Flow A applies to every turn).
4. Loop: Claude returns `run_python(code)` → `Sandbox.run` executes on tokenised data → output (tokens) goes back as
   `tool_result`. `save_chart` writes two copies (agent's with tokens; user's with every matplotlib text artist
   re-hydrated); `save_file` outputs are re-hydrated with `Rehydrator.file`.
5. Final answer re-hydrated; result carries answer (real), answer_tokenised, payloads, charts, files, unknown tokens,
   cost — exactly what the demo's three views render.

## 5. Flow C — Chrome extension on ChatGPT

**Outbound (user → site)**
1. User presses Enter / clicks send → `content.js` capture-phase listener stops the event → `interceptSend`.
2. `redactWithReview` → service worker → `POST 127.0.0.1:8765/v1/redact` (namespace = site).
3. If anything is uncertain (confidence < 0.8) the review sheet opens: detections, reasons, exact outgoing text,
   "always redact" box. Only trusted clicks/keys approve.
4. Composer text replaced with the tokenised text → `clickSend` re-dispatches the send.
   Paste, file picker and drop follow the same idea via `processFiles` → `/v1/redact-file`, redacted `File`s swapped
   in with `DataTransfer` (file names redacted too).
5. **Backstop** (`inject.js`, page world): the site's own `fetch` to the conversation API is re-redacted; uploads not
   produced by Veil get HTTP 451.
6. **Audit** (`background.js`): `webRequest.onBeforeRequest` sees the real body and asks `/v1/guard`; any raw value
   raises an alarm and a log event.
7. Companion down ⇒ send blocked (fail closed).

**Inbound (site → user)**
1. A `MutationObserver` on assistant messages → `scan` → `rewrite` text nodes, batched per animation frame.
2. Unknown tokens → `fetchMissing` → `/v1/tokens` for their values.
3. While streaming, the last token in a node is left alone until streaming stops (it might be half-written).
4. Copy is re-hydrated; downloads go through the service worker → `/v1/rehydrate-file`.
5. `finishTurn` posts a tokenised log event → `/v1/ext/log`.

## 6. Flow D — logs

Event → guard-check → `OpenSearchStore.index` into `veil-logs-YYYY.wWW` (template: keyword filters, text payloads,
`ts desc` sort, best_compression; ISM: hot 7 d → read-only/merge → delete 90 d). `/logs` viewer → `/api/logs/search`
(free text + filters), session replay → `/api/logs/session/{id}`, "show real values" → `/api/logs/reveal` (only works
on the machine that owns the vault). 1M-event benchmark: OpenSearch ~10 ms p50 free-text vs Postgres `ILIKE` ~1.4–2 s.

## 7. How I prove it doesn't leak (tests)

* `tests/test_leakage.py` — generate the tricky dataset, plant 544 known values, run the agent with a scripted fake
  model that also misbehaves, and assert no planted value (in any normalised form) appears in any request, log, or
  the vault DB file.
* `tests/test_detection.py`, `tests/test_rehydration.py` — variants, ambiguity, checksums, streaming splits, files, charts.
* `tests/test_extension_e2e.py` — Playwright loads the real extension against MockChat (a ChatGPT stand-in that
  records every byte received): typed, paste, picker, drop, backstop, blocked upload, copy, download, review.

## 8. Suggested demo order (≈10 min)

1. Landing page (30 s): problem + pitch.
2. `/demo`: load sample → ask "top 3 overdue customers and how to contact them" → walk the three views
   (what you see / what the agent saw / redaction details). Point at `PERSON_999` warning and k-anonymity.
3. Code: `Session` → `Redactor.redact_text` → `Vault` → `EgressGuard` → `anthropic.py` (Flow A).
4. Extension on MockChat: type with a name + phone, paste a CSV, show the review sheet, side panel, the audit count.
5. `/logs`: search, filter by PII type, replay a session, show-real-values; benchmark table.
6. `make test` live: 72 passing, then the leakage test file.

## 9. Questions they'll likely ask — short answers

* **Why typed tokens, not random ids or fake names?** The model can reason with them ("PERSON_017 has 3 loans") and
  re-hydration can find them reliably; fake names collide with real text and can't be reversed safely.
* **"R. Iyer" vs "Ramesh Iyer"?** One token when evidence is strong (shared phone/ID, or unique compatible variant);
  separate when ambiguous ("P. Nair" with Priya and Prakash). Over-merging is worse than splitting.
* **What if detection misses something?** The guard catches any value already known anywhere in the vault; review UI
  for uncertain items; known values propagate into free text. Honest limit: a name never detected anywhere can't be caught.
* **Why a local companion instead of pure browser?** Shares one engine, vault and NER with the SDK; vault never in
  web-page reach; loopback-only with Origin checks.
* **Can ChatGPT's page read the re-hydrated names?** Yes, it's in the DOM — documented. Anything it tries to send is
  re-redacted by the backstop and caught by the audit; roadmap: render real values inside closed shadow roots.
* **Isn't detection hard-coded?** The detectors with real logic are code (as in Phileas/Presidio: a checksum is
  logic, not config). Everything an organisation decides is a policy file: types and actions, custom identifiers with
  named validators, term lists, ignore lists, column rules, thresholds, NER backend. `veil policy check` validates it.
* **Why OpenSearch?** Free-text over payloads is the main query (~150–200× faster than `ILIKE` at 1M); time-based
  indices make retention an index delete. Postgres wins single-session fetch — reported honestly.
* **Scale?** Detection is per-cell regex + small NER (CPU, local); vault lookups are indexed HMACs; logs scale
  horizontally via indices.

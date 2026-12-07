# Veil — design note

*Veil lets people ask any AI about sensitive spreadsheets without the AI ever seeing a real customer.*
One redaction engine (Python) ships as an **SDK** and powers a **Chrome extension** through a loopback-only companion.

## 1. Architecture

```
            trusted boundary: the user's machine
 ┌──────────────────────────────────────────────────────────────────────────┐
 │  Chrome extension                         Veil companion 127.0.0.1:8765   │
 │  content.js: typed/paste/picker/drop ───► /v1/redact /v1/redact-file      │
 │  review sheet (closed shadow DOM)         Redactor ─► Vault (Fernet,      │
 │  on-screen re-hydration (streaming) ◄──── /v1/tokens   HMAC lookups)      │
 │  inject.js (page world): fetch/XHR backstop, upload allow-list            │
 │  background.js: webRequest audit ───────► /v1/guard (EgressGuard)         │
 │                                           /v1/ext/log ─► OpenSearch       │
 │  SDK: Session ─ Redactor ─ Vault ─ EgressGuard ─ Rehydrator ─ logger      │
 │       wrap_anthropic / wrap_openai_compatible / @session.protect          │
 │       Analyst agent: pandas sandbox runs LOCALLY on the tokenised table   │
 └─────────────────────────────────┬────────────────────────────────────────┘
                     tokens only   ▼
                 ChatGPT / Claude API / any LLM or agent
```

Every outbound path ends in the **egress guard**, which does not trust the redactor: it re-scans the serialised
payload for every raw value *and alias* in the vault (digits compared after normalisation, so `+91-98765-43210`
matches `098765 43210`) and raises `LeakError` (SDK) or blocks (extension backstop) on a hit. Findings report
type + token, never the value.

## 2. PII detection

| Layer | What it catches | Why |
|---|---|---|
| Column profiling | header rules + value sampling (≥60% of a column matches a type) | structured columns are the bulk of PII and are cheap to classify reliably |
| Validated patterns | email, UPI, PAN (4th-char entity code), **Aadhaar with Verhoeff checksum**, cards with Luhn, Indian mobiles in every common format, landlines, account numbers by context, IPs, DOB by context, addresses (house no. + road/nagar/layout… + pincode) | checksums turn a 12-digit "ref no" into a non-match while a real Aadhaar is caught |
| Known-value propagation | every value already tokenised (and its variants "R. Iyer", "Iyer, Ramesh", unique first names) is searched in free text | a customer's name in the *notes* column gets the *same* token as in the name column |
| Name heuristics + NER | honorifics (Mr./Smt./Dr.), context cues ("spoke to", "wife", "guarantor"), a given-name gazetteer, spaCy NER | free text names with no structure; each source has a calibrated confidence |

All of this is driven by a **policy file** (`veil/policies/default.yaml`; organisation files merge over it): which types
are detected and what happens to each (`tokenise` / `generalise` / `keep`), custom identifiers as data (regex + context
words + a named validator: Verhoeff, Luhn, mod-97, GSTIN mod-36…; or a term list with fuzzy matching), ignore lists,
column rules, word lists, generalisation and k-anonymity settings, the NER backend (spaCy, GLiNER or none) and the
review threshold. Detectors with real logic (Aadhaar scoring, phone normalisation) stay as recognizer classes; what an
organisation configures is data. Policies are validated before use (unknown validators, bad actions, regexes with
catastrophic backtracking are all rejected together), and policy regexes run with a per-match timeout.

Confidence < 0.8 (policy `review_threshold`) = **uncertain**. Policy is *redact anyway, then surface*: the SDK report and the extension's review
sheet list uncertain items so a person can untick false positives (privacy fails closed, usability is recovered by review).
A user can also add a value that must always be redacted.

## 3. Tokenisation and the vault

* Typed, consistent tokens `TYPE_NNN` (`PERSON_017`). Distinctive type words make lenient re-hydration safe.
* Lookup key = HMAC(namespace, type, normalised value). Phones normalise to the 10-digit subscriber number, emails
  lowercase, names lose honorifics/punctuation and "Surname, First" is reordered — so the same real value maps to
  the same token across the whole file, every format.
* Vault: SQLite, every value and alias **Fernet-encrypted**; key in `~/.veil/vault.key` (0600) or `VEIL_VAULT_KEY`.
  The DB never contains plaintext (tested). **Namespaces** isolate datasets: tokens are consistent within an
  upload/session but not across unrelated ones, so a provider cannot link people across conversations. The extension
  uses one namespace per site so earlier conversations still re-hydrate.

### Consistency: "R. Iyer" vs "Ramesh Iyer" — one token or two?
**One, when the evidence is strong; two when it is ambiguous.** In order:
1. *Record linkage*: the variant shares a phone/email/customer-id/PAN with a known person and the names are compatible → same token.
2. *Unique compatible variant*: initial + surname, surname-first, a typo within one transposition (OSA ≥ 0.75), or a first name that
   belongs to exactly one known person → same token.
3. *Ambiguous* ("P. Nair" when both Priya and Prakash Nair exist) → its **own** token, recorded in the link audit.

What breaks either way: **two tokens for one person** splits aggregates ("top customers" undercounts Ramesh); **one token
for two people** merges them and, worse, re-hydrates a sentence about Prakash as "Priya". Over-merging is the more harmful
error (wrong person on screen, wrong person called), so ambiguity defaults to separate tokens.
The canonical display value is the first full spelling seen, so the user reads "Ramesh Iyer" even where the source said "R. Iyer".

## 4. Analysis-preserving redaction

| Field | Treatment | Reason |
|---|---|---|
| Names, phone, email, Aadhaar, PAN, account, card, UPI, customer ID, full address | **tokenise** | direct identifiers; analysis only needs identity *equality*, which tokens preserve |
| Address | tokenise + derive `address_city` if there is no city column | city is analytical, the street is identifying |
| Date of birth | **generalise** → 10-year `age_band` | exact DOB is a strong quasi-identifier; age-band trends survive |
| Age | 10-year band | same |
| Pincode | first 3 digits (`560xxx`) = sorting district | regional analysis without pinpointing a street |
| Amounts, transaction/due dates, days past due, city, state, region, product, status | **keep** | the questions are about these; a month-only date would break "days overdue" |
| Free text | scan cell-by-cell; PII replaced inline, text kept | complaints/notes must stay summarisable |

### Re-identification risk
Kept columns can still single someone out (e.g. the only 60–69 borrower in Bhubaneswar). Veil measures **k-anonymity**
over kept quasi-identifiers (city, state, region, gender, age band, pincode prefix) and applies a mitigation ladder
until each combination covers ≥ k people (default 3): suppress pincode prefix → widen age bands to 20 years. Whatever
remains is reported (`min_k`, number of small groups) in the redaction plan, not hidden. Further mitigations noted for
production: suppress rare categories, add an LLM-side instruction never to describe individuals by attributes, and
only send aggregates (not rows) for "aggregate-only" policies.

## 5. Agent output and re-hydration

* Lenient matcher: `PERSON_017`, `PERSON_17`, `person-017`, `PERSON#17`, markdown-escaped `PERSON\_017`, and the
  space form `Person 17` (space form only for PERSON or ALL-CAPS, so "account 5 days late" is untouched).
* **Invented tokens** (`PERSON_999`) are left as-is and reported (`unknown_tokens`) — never guessed.
* Streams: `StreamRehydrator` holds back a trailing fragment that could still become a token (`PERS`, `PERSON_0`);
  the extension skips the last match of a still-streaming text node and re-scans when streaming stops.
* Tables/JSON/DataFrames (cells, headers, index), **XLSX/CSV/DOCX files** (runs re-joined so a token split across
  Word runs is fixed), and **charts**: the analyst's sandbox saves two copies of each figure — the agent's (tokens)
  and the user's, produced by rewriting every matplotlib text artist (title, ticks, legend, annotations).
* Tool calls (SDK): `tool_use` inputs are re-hydrated so local tools receive real values; tool results are redacted
  before they go back. Tools that work on the tokenised data (the pandas sandbox) are declared `token_space_tools`.
  When re-hydrated assistant turns are appended to history, the wrapper swaps the **exact original tokenised block**
  back in, so the model sees byte-identical history (signed thinking blocks stay valid).
* The analyst agent never receives the dataset: it gets the schema, 5 tokenised sample rows and the question; it
  writes pandas code that runs **locally** (subprocess, `python -I`, network disabled) on the tokenised table, so any
  question — trend, comparison, aggregation, chart, export — works without a fixed query set.

## 6. Extension design

* **Input paths**: capture-phase listeners beat the site's handlers — `keydown Enter` and send-button click (typed text),
  `paste` (text and files), `change`/`input` on file inputs (picker; redacted `File`s are swapped in via `DataTransfer`),
  `drop` (re-routed into the file input). Redacted file names too (`ramesh_statement.csv` → `PERSON_001_statement.csv`).
* **Backstop** in the page's main world: wraps `fetch`/`XMLHttpRequest`; chat request bodies are redacted again (catches
  edit/regenerate paths that skip the composer), and uploads not produced by Veil are refused (HTTP 451). It never holds
  vault values: it can only ask for *redaction*; copy events are reported one-way.
* **Independent audit**: the service worker observes every request body sent to the site (`webRequest`, which page
  JavaScript cannot tamper with) and asks the guard about it. MV3 cannot block there, so this is the alarm + proof layer:
  in testing it caught a raw payload when the page-world backstop had failed to load.
* **Uncertainty UX**: a review sheet (closed shadow root; only `isTrusted` clicks/keys count, so the site cannot auto-approve)
  lists each detection, its confidence and reason, the exact text the site will receive, and an "always redact" box.
  Files show the column plan and a preview of the redacted file. Unsupported files (images) are removed unless the user opts in.
* **Fail closed**: companion offline ⇒ nothing is sent; the badge and in-page pill say so.
* Re-hydration in place on text nodes, batched per animation frame; copies (site copy button patched one-way) and blob/https
  downloads are re-hydrated; a side panel shows the three views per turn plus the audit count.
* **Known limit**: re-hydrated text sits in the page DOM, so the site's own scripts *could* read it. Anything the page tries to
  send back is caught by the backstop and the audit; a stricter mode would render real values inside closed shadow roots so the
  page DOM only ever contains tokens (next on the roadmap).
* New site = one adapter in `sites.js` (selectors + request shape) + host permission. New SDK provider = ~60 lines
  (`adapters/openai_compat.py` is the template) or just `@session.protect` around any function.

## 7. Logging and search

One event per model call / chat turn: session id, turn, user, source (`sdk`/`extension`), site, model, timestamps,
latency, tokens, cost, **tokenised** question/payload/response, `pii_counts` per type, `pii_types`, `tokens_sent`,
`unknown_tokens`, guard verdict + payload SHA-256, and the vault namespace (a reference, not a secret) so the local log
viewer can re-hydrate a replay on the machine that owns the vault. Every log document is itself guard-checked before it is written.

**OpenSearch** (SQLite FTS5 fallback for zero-dependency use): index template with explicit mappings (`keyword` filters,
`text` payloads with a standard tokenizer that keeps `PERSON_017` as one term, `scaled_float` cost, typed `pii_counts`),
`best_compression`, index sorted by `ts desc`, **weekly** time-based indices (`veil-logs-2026.w48`; daily above ~10M
events/day), and an ISM policy: hot 7 d → read-only + force-merge → delete at 90 d. Benchmark: `docs/benchmark.md`.

## 8. Trade-offs and known limitations

* Free-text name recall is the weakest link (rules + gazetteer + small NER). Mitigations: propagation of known names,
  privacy-first redaction of low-confidence hits, user review, and the guard (which only knows values already in the vault —
  a name never detected anywhere cannot be caught by it).
* Re-hydration needs the model to keep tokens recognisable; paraphrases ("the Iyer account") cannot be restored.
* Tokenising names removes signals some questions need (gender from name, family relationships). Generalised
  attributes can be added as columns where a task needs them.
* PDFs/DOCX are re-emitted as redacted text, not re-laid-out documents. Images are not OCR'd (blocked by default).
* Charts produced remotely (e.g. ChatGPT's code interpreter images) cannot be re-hydrated pixel-wise; the SDK path
  avoids this by rendering charts locally.
* The sandbox is a subprocess with networking disabled; production should use a container/VM with no network.

# Veil — product

**Name**: Veil. **One line**: *Ask AI anything about your customer data. Without showing it a single customer.*

## Who buys it

| | Who | Pain today | Why Veil |
|---|---|---|---|
| **Primary buyer** | Head of risk / compliance / InfoSec at an Indian lender, NBFC, insurer or fintech (50–2,000 staff) | Analysts already paste customer sheets into ChatGPT; the only lever is "ban AI", which loses productivity and does not work | Lets them *allow* AI with proof (audit log, guard verdict per payload) — fits DPDP Act 2023 duties on purpose limitation and processor disclosure |
| **User** | Collections, credit, ops and CX analysts; data/AI engineers | Manual masking in Excel breaks the analysis and has to be undone by hand | Upload as usual, get real names back, nothing to undo |
| **Developer** | Teams building internal agents on Claude/OpenAI | Each team re-implements masking, usually only for the prompt (not tool calls, logs or charts) | One wrapper; tool calls, streams, files and logs covered |

Beachhead: collections/recovery teams at NBFCs — heavy spreadsheet work, dense PII (Aadhaar, PAN, phones), regulator
attention, and clear time savings.

## Pricing (per seat / month)

| Team ₹1,500 | Business ₹4,000 | Enterprise — talk to us |
|---|---|---|
| Extension (ChatGPT), SDK, local logs + search | Central OpenSearch log index, SSO, admin policies (types, always-review), DPDP audit reports | On-prem / VPC, KMS/HSM-managed vault keys, custom detectors, agent-platform integrations |

Rationale: priced below the AI seat it protects (~₹1,700–2,500/mo for a ChatGPT Team/Business seat) at the entry tier;
Business is priced on the compliance value (central evidence, policy control). 14-day free pilot on synthetic + one
real team's data.

## Onboarding (5 minutes)

1. `make setup && make serve` (later: signed installer / MSI with the companion as a background service).
2. Load the extension; the popup shows "Companion connected" and a 30-second test (paste the sample row, see the token).
3. First real upload opens the review sheet with the column plan — the user sees exactly what the site will receive.
4. Admin (Business): policy file + central log endpoint pushed via Chrome enterprise policy.

## Roadmap / next steps

1. **Stricter display mode**: real values rendered inside closed shadow roots so the site's DOM only ever has tokens.
2. More sites: Claude.ai, Gemini, Copilot adapters (one `sites.js` entry each) + a site-adapter conformance test.
3. Detection: a small fine-tuned NER for Indian names/addresses in Hinglish; per-org custom detectors (employee IDs, policy numbers).
4. OCR for images/scanned PDFs; layout-preserving DOCX/PDF redaction.
5. Central deployment: shared vault per team (KMS), SSO, role-based "show real values" in the log viewer.
6. Aggregate-only policy: send summaries instead of rows for the most sensitive datasets.
7. Certifications: SOC 2 Type I, ISO 27001; DPDP data-protection-impact template.

## Risks

* Chat sites change their DOM/API often → adapters + backstop + independent audit; adapter health telemetry (no content).
* Recall of free-text names can never be 100% → privacy-first defaults + review + guard; publish measured recall.
* Browser vendors' extension policy changes (MV3) → SDK and a desktop proxy as fallbacks.

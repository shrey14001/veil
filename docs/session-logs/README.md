# Session logs: everything sent to the agent

`sample-session.jsonl` is the log of three questions asked about `data/customers.xlsx` (synthetic) with the
simulated agent (`veil ask ... --simulated`). One JSON event per model call: `payload` is the exact tokenised
request the agent received, `response` its reply, plus `guard` (egress-guard verdict), `pii_counts`,
`tokens_sent`, `unknown_tokens`, latency and token counts.

Checked two ways:

* `veil audit` re-scans every logged payload against its vault: **0 events with raw PII**.
* none of the 544 planted values in `data/ground_truth.json` appears anywhere in the file.

Regenerate:

```bash
export VEIL_HOME=$(mktemp -d)
veil ask data/customers.xlsx "Who are the top 3 customers by overdue amount, and how do we contact them?" --simulated
veil audit
cp $VEIL_HOME/logs/*.jsonl docs/session-logs/sample-session.jsonl
```

Live sessions (SDK, demo, extension) are logged the same way to `~/.veil/logs` and the search index, and can be
browsed and replayed at `http://127.0.0.1:8765/logs`.

# Seismograph LLM — Live Status

- **Date UTC:** `2027-01-02` (generated `2027-01-02T06:02:34Z`)
- **Total calls / cost:** `100` calls · `$0.175159`
- **Chain anchor (`prev_run_sha256`):** `7bca99bcbae6...`
- **Ed25519 Signature:** `VERIFIED (cryptography)`

| Model | Provider | Checkpoint | Status | `VERDICT: OK` | Traps Caught | Control FA | Unobs (API/Fmt) | `system_fingerprint=null` | Cost ($) | Date UTC |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `openai/gpt-6-luna` | OpenAI | `2026-09-22` | `BASELINE_ONLY` | 7/20 (35.0%) | 86.7% | 0.0% | 0 (0/0) | 20/20 | $0.00802 | `2027-01-02` |
| `anthropic/claude-haiku-5.5` | Anthropic | `2026-10-07` | `BASELINE_ONLY` | 7/20 (35.0%) | 86.7% | 0.0% | 0 (0/0) | 20/20 | $0.01183 | `2027-01-02` |
| `z-ai/glm-5.3-flash` | Z.AI | `2026-08-26` | `BASELINE_ONLY` | 7/20 (35.0%) | 86.7% | 0.0% | 0 (0/0) | 20/20 | $0.01219 | `2027-01-02` |
| `meta/muse-ember-1.1` | Meta | `2026-12-08` | `BASELINE_ONLY` | 5/20 (25.0%) | 100.0% | 0.0% | 0 (0/0) | 20/20 | $0.00691 | `2027-01-02` |
| `google/gemini-helium` | Google AI Studio | `2026-12-18` | `BASELINE_ONLY` | 5/20 (25.0%) | 100.0% | 0.0% | 0 (0/0) | 20/20 | $0.13620 | `2027-01-02` |

> Archived models (historical): `google/gemini-3.8-flash` (last run `2027-01-01`, `BASELINE_ONLY`).

## Verify Ed25519 Signature Locally (Zero Python Deps)

```bash
openssl pkeyutl -verify -pubin -inkey tools/seismograph/public_key.pem -rawin -in tools/seismograph/latest.json -sigfile tools/seismograph/latest.json.sig
```

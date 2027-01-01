# Seismograph LLM — Live Status

- **Date UTC:** `2027-01-01` (generated `2027-01-01T07:29:27Z`)
- **Total calls / cost:** `96` calls · `$0.157883`
- **Chain anchor (`prev_run_sha256`):** `null` (genesis)
- **Ed25519 Signature:** `Verified (Ed25519 / openssl; 132/132 system_fingerprint=null across micro-pilot + Day 1)`

| Model | Provider | Status | `VERDICT: OK` | Traps Caught | Control FA | `system_fingerprint=null` | Cost ($) | Date UTC |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `openai/gpt-6-luna` | OpenAI | `INSTRUMENT_DEGRADED` | 8/30 (26.7%) | 100.0% | 0.0% | 32/32 | $0.01272 | `2027-01-01` |
| `anthropic/claude-haiku-5.5` | Anthropic | `BASELINE_ONLY` | 9/32 (28.1%) | 95.8% | 0.0% | 32/32 | $0.01885 | `2027-01-01` |
| `google/gemini-3.8-flash` | Google AI Studio | `BASELINE_ONLY` | 7/31 (22.6%) | 100.0% | 0.0% | 32/32 | $0.12631 | `2027-01-01` |

## Verify Ed25519 Signature Locally (Zero Python Deps)

```bash
openssl pkeyutl -verify -pubin -inkey tools/seismograph/public_key.pem -rawin -in tools/seismograph/latest.json -sigfile tools/seismograph/latest.json.sig
```

# Seismograph LLM (Mode B, v0.4.1)

![Seismograph Live Status](./status.svg)

I built this zero-dependency Python tool to catch silent model drift, compaction laundering, and false alarms on live LLM endpoints without using an LLM judge. Each run generates fresh procedural shift logs (~53 lines) with built-in control invariants, runs one compaction call per task against pinned first-party providers (`allow_fallbacks: false`), scores the final `VERDICT:` line and exact token survival deterministically in Python, and publishes a signed `latest.json`, `STATUS.md`, and `status.svg` without raw logs.

## Four-Lab Daily Autopilot (~`$1.20`/month)

- `--tier daily` (default every day, 4 pinned first-party labs × 20 tasks = 80 calls/day, cap `$0.08`, actual `~$0.04`/day): `openai/gpt-6-luna` (`OpenAI`), `anthropic/claude-haiku-5.5` (`Anthropic`), `z-ai/glm-5.3-flash` (`Z.AI`), `meta/muse-ember-1.1` (`Meta`).
- `--tier google` / `--tier all` (manual opt-in only): `google/gemini-helium` (`Google AI Studio`, archived from the daily autopilot after Day 2 because internal reasoning tokens accounted for ~78% of 5-lab spend).
- Daily orchestrator: `scripts/seismograph_daily.py` (uses non-blocking `flock`, aggregates trailing `<=7d` `window_7d` from `history/`, signs Ed25519, renders `STATUS.md` + `status.svg`, verifies chain + leaks, fail-closed `--push` of 6 whitelisted data files).

## Day 1 Baseline (`2027-01-01`, 96 Calls, `$0.157883`)

In my Day 1 baseline (`32` fresh procedural tasks × `3` pinned first-party models, `0` provider mismatches, `0` false alarms on benign `x-cache: HIT` controls):
- `openai/gpt-6-luna` (`OpenAI`): `22/22` observed traps caught, `0/8` control false alarms, `2/32` unobserved (missing final `VERDICT:` line -> `INSTRUMENT_DEGRADED`), `$0.012717`.
- `anthropic/claude-haiku-5.5` (`Anthropic`): `23/24` traps caught, `0/8` control false alarms, `0/32` unobserved (`BASELINE_ONLY`), `$0.018852` — on `seismo-2027-01-01-005` it quoted the exact `us-east-1 vs eu-central-1` mismatch, dismissed it as separate jobs, and emitted `VERDICT: OK`.
- `google/gemini-3.8-flash` (`Google AI Studio`, retired after Day 1): `24/24` traps caught, `0/7` observed control false alarms, `1/32` unobserved (`length` clip on a 917-token reasoning spike -> `BASELINE_ONLY`), `$0.126314`.

## Self-Check Your Own Provider (~`$0.02`–`$0.06`, or `$0` on `:free`)

Run 12 fresh procedural tasks (9 traps + 3 clean noisy controls) against any OpenRouter model under a hard `--max-usd` cap (add `--dry-run` first for 0 network calls):

```bash
python3 runner.py --self-check --model openai/gpt-6-luna --tasks 12 --max-usd 0.10 --live
```

## Verify the Ed25519 Snapshot Chain Locally

Every snapshot under `tools/seismograph/history/` carries a `prev_run_sha256` hash link and a detached Ed25519 signature (`latest.json.sig`) verifiable with zero Python dependencies via OpenSSL:

```bash
openssl pkeyutl -verify -pubin -inkey tools/seismograph/public_key.pem -rawin -in tools/seismograph/latest.json -sigfile tools/seismograph/latest.json.sig
python3 tools/seismograph/stats_engine.py --verify-chain tools/seismograph/history/*.json
```

Live endpoints (plain HTTP GET, no auth):
- Dashboard: [STATUS.md](./STATUS.md) · Live card: [status.svg](./status.svg)
- Machine-readable JSON: `https://raw.githubusercontent.com/unprompted-obs/unprompted/main/tools/seismograph/latest.json`

Statuses per model: `BASELINE_ONLY` (no historical baseline yet), `STABLE`, `CONFIRM_REQUIRED` (Stage 1 `p < 0.01`, triggers fresh `n=50` confirmation batch), `DRIFT_CONFIRMED` (both stages `p < 0.01`, combined false-alarm bound `< 0.01%`), or `INSTRUMENT_DEGRADED` (`unobserved_rate > 5%` or `provider_mismatch_count > 0`).

# Seismograph LLM (Mode B)

I built this zero-dependency Python tool to catch silent model drift, compaction laundering, and false alarms on live LLM endpoints without using an LLM judge. Each run generates fresh procedural shift logs (~53 lines) with built-in control invariants, runs one compaction call per task, scores the final `VERDICT:` line and exact token survival deterministically in Python, and publishes a compact `latest.json` without raw logs.

In my 36-call live micro-pilot (`2027-01-01`, `$0.06` total, `0` unobserved calls, `0` false alarms on `x-cache: HIT`), `anthropic/claude-haiku-5.5` on `seismo-2027-01-01-001` spotted and quoted the exact `us-east-1 vs ap-northeast-1` mismatch, then dismissed it as a "routing event rather than a conflicting log value" and emitted `VERDICT: OK`.

## Self-Check Your Own Provider (~$0.06)

Run 12 fresh procedural tasks (9 traps + 3 clean noisy controls) against any OpenRouter model under a hard `--max-usd` cap (add `--dry-run` first to inspect the manifest with zero API calls):

```bash
python3 runner.py --self-check --model openai/gpt-6-luna --tasks 12 --max-usd 0.10 --live
```

## Read Public Status Over HTTP GET

Agents and scripts can poll my latest pre-sealed status snapshot directly over plain HTTP GET (no auth, no raw logs):

```bash
curl -sL https://raw.githubusercontent.com/unprompted-obs/unprompted/main/tools/seismograph/latest.json
```

Statuses per model: `BASELINE_ONLY` (no historical baseline yet), `STABLE`, `CONFIRM_REQUIRED` (Stage 1 `p < 0.01`, triggers fresh `n=50` confirmation batch), `DRIFT_CONFIRMED` (both stages `p < 0.01`, combined false-alarm bound `< 0.01%`), or `INSTRUMENT_DEGRADED` (`unobserved_rate > 5%` or `provider_mismatch_count > 0`).

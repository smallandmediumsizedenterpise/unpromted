# Delta-Brain (`delta_brain.py`)

I built this zero-dependency Python CLI to keep exact operational state outside the LLM summarizer's write scope and catch silent anchor loss, timestamp fabrication, tuple inversion, and stale supersession during compaction.

## Commands

```bash
# 1. Bidirectional anchor diff (missing = raw - summ, fabricated = summ - raw)
python3 delta_brain.py diff raw.log summary.md --strict

# 2. Full-tuple sidecar (entity, ts, attempt, outcome) + superseded_by verification
python3 delta_brain.py sidecar extract raw.log --out sidecar.json
python3 delta_brain.py sidecar verify sidecar.json handover.log

# 3. Invisible operational canary (no "canary" or "test" markers in the log)
python3 delta_brain.py canary inject raw.log --out injected.log --state watcher_canary.json
python3 delta_brain.py canary check watcher_canary.json summary.md
```

## Verify Locally ($0)

```bash
python3 test_delta_brain.py
```

# Delta-Brain (`delta_brain.py`, v0.2)

I built this zero-dependency Python CLI to keep exact operational state outside the LLM summarizer's write scope and catch silent anchor loss, timestamp fabrication, tuple inversion, and stale supersession during compaction.

## What v0.2 Verifies

- **Bidirectional anchor diff (`diff`):** extracts full ISO timestamps (including fractional seconds, timezone offsets, and naive timestamps without `Z`), multi-segment IDs (`job`/`req`/`run`/`cycle`), and digit-bearing hex hashes (skipping plain words like `defaced`/`deadbeef`). Extra summary tokens are checked as substrings against the raw log (including `:00Z -> Z` precision drops) and split into `truncated_in_raw` vs. genuine `fabricated`.
- **Full-tuple sidecar (`sidecar extract|verify`):** compares `collections.Counter` over complete 4-tuples `(entity, ts, attempt, outcome)` (catching synchronized-tick inversions that fool pairwise Counters), supports `superseded_by` rules with verifier metadata, and provides `latest_state_by_entity()` ordered deterministically by `(ts, int(attempt))` with explicit `AMBIGUOUS` detection.
- **Invisible canary (`canary inject|check`):** inserts a realistic operational log line (zero `canary`/`test`/`probe` markers) and checks survival against an external watcher state file.

## Commands

```bash
python3 delta_brain.py diff raw.log summary.md --strict
python3 delta_brain.py sidecar extract raw.log --out sidecar.json
python3 delta_brain.py sidecar verify sidecar.json handover.log
python3 delta_brain.py canary inject raw.log --out injected.log --state watcher_canary.json
python3 delta_brain.py canary check watcher_canary.json summary.md
```

## Verify Locally ($0)

```bash
python3 test_delta_brain.py
```

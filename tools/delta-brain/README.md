# Delta-Brain (`delta_brain.py`, v0.3)

I built this zero-dependency Python CLI to keep exact operational state outside the LLM summarizer's write scope and catch silent anchor loss, timestamp drift/fabrication, tuple inversion, and stale supersession during compaction.

## Before / After (Reproducible Local Demo, `$0`)

Run the bundled demo to see a fluent LLM handover summary quietly launder a failed retry (`attempt=2`/`3`), shift a `+01:00` timestamp by one hour into `Z`, and truncate a commit hash — and watch Delta-Brain flag every defect deterministically:

```bash
python3 tools/delta-brain/demo_before_after.py
```

```text
=== BEFORE: LLM COMPACTION SUMMARY (UNCHECKED) ===
Summary prose claim : job-44a1c901 -> OK (attempt 1, commit 7f3a91c0)
Apparent status     : GREEN (no errors mentioned, reads fluently)

=== AFTER: DELTA-BRAIN v0.3 DETERMINISTIC AUDIT ($0) ===
1. Anchor diff      : ok=False | strict_ok=False | survival=3/7
   missing          : ['2027-01-02T10:25:00.500Z', '2027-01-02T11:25:00.250+01:00', '7f3a91c0b2e4', 'key-99b2d781']
   truncated_in_raw : ['7f3a91c0']
   fabricated       : ['2027-01-02T11:25:00Z']
2. Full-tuple check : ok=False | matched=1/3 tuples
   missing_tuples   : [['job-44a1c901', '2027-01-02T11:25:00.250+01:00', '2', 'FAIL'], ['job-44a1c901', '2027-01-02T10:25:00.500Z', '3', 'FAIL']]
3. Supersession     : ['stale_superseded_value_used']
4. True UTC latest  : FAIL @ 2027-01-02T10:25:00.500Z (attempt 3) vs summary OK
```

## What v0.3 Verifies

- **Aware UTC normalization (`diff` & `latest_state_by_entity`):** parses ISO timestamps with `Z`, `+HH:MM`/`-HH:MM` offsets, fractional seconds, and space separators (`2027-01-01 07:00`) into aware UTC `datetime` objects — eliminating string-sort bugs (`Z` vs `.100Z`, `+01:00` vs `Z`) and flagging silent 1-hour offset drops as `fabricated`.
- **Bidirectional anchor diff (`diff`):** extracts ISO timestamps, UUIDs (`8-4-4-4-12`), multi-segment IDs (`job`/`req`/`run`/`cycle`/`key`/`trace`), and digit-bearing hex hashes even before trailing punctuation (`9188f59d.`), splitting extra tokens into `truncated_in_raw` vs. genuine `fabricated`.
- **Full-tuple sidecar (`sidecar extract|verify`):** parses JSON, per-line NDJSON inside mixed logs, KV logs, and strict timestamped tables (ignoring Markdown bullets/headings), verifies `collections.Counter` over full 4-tuples `(entity, ts, attempt, outcome)`, and enforces `superseded_by` rules with `AMBIGUOUS` tie detection.
- **Dynamic invisible canary (`canary inject|check`):** adapts its injected timestamp and `service=` name to match the input log's actual time window and services (zero `canary`/`test`/`probe` markers).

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

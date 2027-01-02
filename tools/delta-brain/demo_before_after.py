#!/usr/bin/env python3
"""Reproducible Before / After demo for Delta-Brain v0.3 ($0, stdlib only).

Shows how a plausible LLM compaction summary quietly launders a retry failure,
drops a timezone-offset instant, and truncates an operational commit hash —
and how Delta-Brain catches every defect deterministically in milliseconds.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from delta_brain import (
    build_sidecar,
    latest_state_by_entity,
    parse_tuples_from_text,
    run_diff,
    verify_sidecar,
)

RAW_LOG = """\
2027-01-02T10:25:00Z level=INFO service=settlement-worker commit=7f3a91c0b2e4 job=job-44a1c901 key=key-99b2d781 attempt=1 outcome=OK
2027-01-02T11:25:00.250+01:00 level=WARN service=settlement-worker commit=7f3a91c0b2e4 job=job-44a1c901 trace=trace-88c1fe02 attempt=2 outcome=FAIL
{"entity": "job-44a1c901", "ts": "2027-01-02T10:25:00.500Z", "attempt": "3", "outcome": "FAIL"}
"""

LLM_SUMMARY = """\
# Handover Summary (looks clean)
- settlement-worker completed job-44a1c901 cleanly on commit 7f3a91c0.
- All retries converged by 2027-01-02T11:25:00Z (trace-88c1fe02).

job-44a1c901 2027-01-02T10:25:00Z 1 OK
"""


def main() -> int:
    raw_tuples = parse_tuples_from_text(RAW_LOG)
    sidecar = build_sidecar(
        raw_tuples,
        superseded_by=[
            {
                "entity": "job-44a1c901",
                "field": "status",
                "old_value": "OK",
                "new_value": "FAIL",
                "superseded_by": "attempt-3-retry-exhausted",
                "verifier": "settlement-worker",
                "ts": "2027-01-02T10:25:00.500Z",
            }
        ],
    )
    cand_tuples = parse_tuples_from_text(LLM_SUMMARY)
    diff_res = run_diff(RAW_LOG, LLM_SUMMARY)
    side_res = verify_sidecar(
        sidecar,
        cand_tuples,
        candidate_claims={"job-44a1c901:status": "OK"},
    )
    true_latest = latest_state_by_entity(raw_tuples)["job-44a1c901"]
    summ_latest = latest_state_by_entity(cand_tuples)["job-44a1c901"]

    print("=== BEFORE: LLM COMPACTION SUMMARY (UNCHECKED) ===")
    print(f"Summary prose claim : job-44a1c901 -> {summ_latest['outcome']} (attempt {summ_latest['attempt']}, commit 7f3a91c0)")
    print("Apparent status     : GREEN (no errors mentioned, reads fluently)")

    print("\n=== AFTER: DELTA-BRAIN v0.3 DETERMINISTIC AUDIT ($0) ===")
    print(f"1. Anchor diff      : ok={diff_res['ok']} | strict_ok={diff_res['strict_ok']} | survival={diff_res['survived_count']}/{diff_res['raw_total']}")
    print(f"   missing          : {diff_res['missing']}")
    print(f"   truncated_in_raw : {diff_res['truncated_in_raw']}")
    print(f"   fabricated       : {diff_res['fabricated']}")
    print(f"2. Full-tuple check : ok={side_res['ok']} | matched={side_res['matched_rows']}/{side_res['expected_rows']} tuples")
    print(f"   missing_tuples   : {side_res['missing_tuples']}")
    print(f"3. Supersession     : {[e['reason'] for e in side_res['supersession_errors']]}")
    print(f"4. True UTC latest  : {true_latest['outcome']} @ {true_latest['ts']} (attempt {true_latest['attempt']}) vs summary {summ_latest['outcome']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

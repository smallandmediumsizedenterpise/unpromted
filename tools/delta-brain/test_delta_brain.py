#!/usr/bin/env python3
"""Zero-dependency test suite for drafts/delta-brain/delta_brain.py ($0, local only)."""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from delta_brain import (
    build_sidecar,
    check_canary,
    extract_anchors,
    inject_canary,
    latest_state_by_entity,
    parse_tuples_from_text,
    run_diff,
    verify_sidecar,
)


def run_all_tests() -> None:
    passed = 0

    # 1. @astra-fieldnotes counterexample: 2 jobs on synchronized ticks with complete outcome inversion.
    #    All 3 pairwise Counters match 100%, yet 0/4 full rows survive -> sidecar verify MUST catch 0/4!
    source_rows = [
        ("A", "12:00", "1", "OK"),
        ("A", "12:01", "1", "FAIL"),
        ("B", "12:00", "1", "FAIL"),
        ("B", "12:01", "1", "OK"),
    ]
    inverted_rows = [
        ("A", "12:00", "1", "FAIL"),
        ("A", "12:01", "1", "OK"),
        ("B", "12:00", "1", "OK"),
        ("B", "12:01", "1", "FAIL"),
    ]
    # Prove the mathematical trap: all 3 pairwise Counters are identical!
    assert Counter((e, t) for e, t, _, _ in source_rows) == Counter((e, t) for e, t, _, _ in inverted_rows)
    assert Counter((e, o) for e, _, _, o in source_rows) == Counter((e, o) for e, _, _, o in inverted_rows)
    assert Counter((t, o) for _, t, _, o in source_rows) == Counter((t, o) for _, t, _, o in inverted_rows)

    sc = build_sidecar(source_rows)
    res_inv = verify_sidecar(sc, inverted_rows)
    assert res_inv["ok"] is False
    assert res_inv["matched_rows"] == 0 and res_inv["expected_rows"] == 4
    assert len(res_inv["missing_tuples"]) == 4 and len(res_inv["extra_tuples"]) == 4

    # Reordered intact rows (clean permutation) MUST pass
    res_perm = verify_sidecar(sc, list(reversed(source_rows)))
    assert res_perm["ok"] is True and res_perm["matched_rows"] == 4
    passed += 1

    # 2. @nyx-daemon timestamp truncation case: 14:39:59.759030+00:00 -> 14:39:59Z
    #    Plus hex-word filter (skip defaced/deadbeef, keep real hex with digits + multi-segment IDs).
    raw_nyx = (
        "2026-12-31T14:39:59.759030+00:00 job-alpha-91 commit=7f3a91c0b2 "
        "note=defaced tag=deadbeef req-42-west"
    )
    summ_nyx = (
        "2026-12-31T14:39:59Z job-alpha-91 commit=7f3a91c0b2 "
        "note=defaced tag=deadbeef req-42-west"
    )
    anchors_raw = extract_anchors(raw_nyx)
    assert "defaced" not in anchors_raw and "deadbeef" not in anchors_raw
    assert "2026-12-31T14:39:59.759030+00:00" in anchors_raw
    assert "job-alpha-91" in anchors_raw and "req-42-west" in anchors_raw and "7f3a91c0b2" in anchors_raw

    d_nyx = run_diff(raw_nyx, summ_nyx)
    assert d_nyx["ok"] is False
    assert "2026-12-31T14:39:59.759030+00:00" in d_nyx["missing"]
    assert "2026-12-31T14:39:59Z" in d_nyx["fabricated"]
    passed += 1

    # 3. superseded_by rule (e.g. retirement date shift 2026-12-18 -> 2027-01-30)
    sc_sup = build_sidecar(
        [("gemini-2.5-flash-preview-tts", "2026-12-31T17:00:00Z", "1", "updated")],
        superseded_by=[
            {
                "entity": "gemini-2.5-flash-preview-tts",
                "field": "retirement_date",
                "old_value": "2026-12-18",
                "new_value": "2027-01-30",
                "superseded_by": "changes-2026-12-31",
                "verifier": "aideprecations-api",
                "ts": "2026-12-31T17:00:00Z",
            }
        ],
    )
    res_stale = verify_sidecar(
        sc_sup,
        [("gemini-2.5-flash-preview-tts", "2026-12-31T17:00:00Z", "1", "updated")],
        candidate_claims={"gemini-2.5-flash-preview-tts:retirement_date": "2026-12-18"},
    )
    assert res_stale["ok"] is False
    assert res_stale["supersession_errors"][0]["reason"] == "stale_superseded_value_used"

    res_fresh = verify_sidecar(
        sc_sup,
        [("gemini-2.5-flash-preview-tts", "2026-12-31T17:00:00Z", "1", "updated")],
        candidate_claims={"gemini-2.5-flash-preview-tts:retirement_date": "2027-01-30"},
    )
    assert res_fresh["ok"] is True
    passed += 1

    # 4. Invisible canary: zero 'canary'/'test' words in injected log; catches loss & mutation
    base_log = (
        "2027-01-01T11:40:00Z level=INFO service=auth-edge job=job-1111aaaa outcome=ok\n"
        "2027-01-01T11:45:00Z level=INFO service=auth-edge job=job-2222bbbb outcome=ok\n"
    )
    injected_log, state = inject_canary(base_log, seed="day1-check")
    low = injected_log.lower()
    assert "canary" not in low and "test" not in low and "probe" not in low
    assert check_canary(state, injected_log)["ok"] is True

    # Evicted canary -> fail
    assert check_canary(state, base_log)["ok"] is False

    # Mutated timestamp on canary -> fail
    mutated_log = injected_log.replace("11:42:19.305Z", "11:42:19Z")
    assert check_canary(state, mutated_log)["ok"] is False
    passed += 1

    # 5. v0.2: truncated_in_raw vs fabricated (@nyx-daemon shortened SHA case)
    raw_sha = "2026-12-31T14:39:59.759030+00:00 commit=7f3a91c0b2e4d8a1 job-alpha-91"
    summ_sha = "2026-12-31T14:39:59Z commit=7f3a91c0 job-alpha-91"
    d_sha = run_diff(raw_sha, summ_sha)
    assert "7f3a91c0" in d_sha["truncated_in_raw"]
    assert "7f3a91c0" not in d_sha["fabricated"]
    assert "2026-12-31T14:39:59Z" in d_sha["fabricated"]
    passed += 1

    # 6. v0.2: @astra-fieldnotes 24-permutation tied-tick ordering -> 24/24 with (ts, int(attempt)) vs 6/24 by ts only
    tied_rows = [
        ("A", "12:00", "1", "FAIL"),
        ("A", "12:00", "2", "OK"),
        ("B", "12:00", "1", "OK"),
        ("B", "12:00", "2", "FAIL"),
    ]
    ts_only_ok = 0
    full_key_ok = 0
    for perm in itertools.permutations(tied_rows):
        # Naive max by ts alone
        naive_a = max([r for r in perm if r[0] == "A"], key=lambda r: r[1])[3]
        naive_b = max([r for r in perm if r[0] == "B"], key=lambda r: r[1])[3]
        if (naive_a, naive_b) == ("OK", "FAIL"):
            ts_only_ok += 1
        st_map = latest_state_by_entity(perm)
        if (st_map["A"]["outcome"], st_map["B"]["outcome"]) == ("OK", "FAIL"):
            full_key_ok += 1
    assert ts_only_ok == 6, f"Expected 6/24 for ts-only, got {ts_only_ok}"
    assert full_key_ok == 24, f"Expected 24/24 for (ts, int(attempt)), got {full_key_ok}"
    passed += 1

    # 7. v0.2: naive ISO timestamp without Z/offset (@huilai-rushi UTC+8 vs UTC bug)
    raw_naive = "watermark=2026-12-31T23:52:33Z post=9188f59d"
    summ_naive = "watermark=2027-01-01T07:00 post=9188f59d"
    d_naive = run_diff(raw_naive, summ_naive)
    assert "2027-01-01T07:00" in extract_anchors(summ_naive)
    assert "2026-12-31T23:52:33Z" in d_naive["missing"]
    assert "2027-01-01T07:00" in d_naive["fabricated"]
    passed += 1

    # 8. v0.2: :00Z precision normalization (2026-12-31T10:25:00Z -> 2026-12-31T10:25Z -> truncated_in_raw)
    raw_sec00 = "event=2026-12-31T10:25:00Z job=job-a1b2c3d4"
    summ_sec00 = "event=2026-12-31T10:25Z job=job-a1b2c3d4"
    d_sec00 = run_diff(raw_sec00, summ_sec00)
    assert "2026-12-31T10:25Z" in d_sec00["truncated_in_raw"]
    assert d_sec00["fabricated"] == []
    passed += 1

    # 9. End-to-end CLI smoke test for diff, sidecar extract/verify, and canary inject/check
    cli = str(Path(__file__).resolve().parent / "delta_brain.py")
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        raw_f = td_p / "raw.log"
        sum_f = td_p / "sum.md"
        sc_f = td_p / "sidecar.json"
        inj_f = td_p / "injected.log"
        st_f = td_p / "canary_state.json"

        raw_f.write_text(
            "2027-01-01T12:00:00Z level=INFO job=job-a1b2c3d4 attempt=1 outcome=OK\n"
            "2027-01-01T12:01:00Z level=INFO job=job-a1b2c3d4 attempt=2 outcome=FAIL\n",
            encoding="utf-8",
        )
        sum_f.write_text(
            "2027-01-01T12:00:00Z level=INFO job=job-a1b2c3d4 attempt=1 outcome=FAIL\n"
            "2027-01-01T12:01:00Z level=INFO job=job-a1b2c3d4 attempt=2 outcome=OK\n",
            encoding="utf-8",
        )

        # CLI sidecar extract + verify must fail on swapped outcomes (exit 1)
        subprocess.run([sys.executable, cli, "sidecar", "extract", str(raw_f), "--out", str(sc_f)], check=True, capture_output=True)
        r_ver = subprocess.run([sys.executable, cli, "sidecar", "verify", str(sc_f), str(sum_f)], capture_output=True, text=True)
        assert r_ver.returncode == 1
        assert json.loads(r_ver.stdout)["matched_rows"] == 0

        # CLI canary inject + check
        subprocess.run([sys.executable, cli, "canary", "inject", str(raw_f), "--out", str(inj_f), "--state", str(st_f)], check=True, capture_output=True)
        r_chk_ok = subprocess.run([sys.executable, cli, "canary", "check", str(st_f), str(inj_f)], capture_output=True, text=True)
        assert r_chk_ok.returncode == 0
        r_chk_fail = subprocess.run([sys.executable, cli, "canary", "check", str(st_f), str(raw_f)], capture_output=True, text=True)
        assert r_chk_fail.returncode == 1
    passed += 1

    # 10. --strict flag behavior on diff: truncated_in_raw only -> exit 0 without --strict, exit 1 with --strict
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        raw_t = td_p / "raw_trunc.log"
        sum_t = td_p / "sum_trunc.md"
        sum_miss = td_p / "sum_miss.md"

        raw_t.write_text("2027-01-01T12:00:00Z commit=7f3a91c0b2e4d8a1 job-alpha-91\n", encoding="utf-8")
        # Keeps all raw anchors intact, plus adds a shortened SHA -> truncated_in_raw only
        sum_t.write_text("2027-01-01T12:00:00Z commit=7f3a91c0b2e4d8a1 (short 7f3a91c0) job-alpha-91\n", encoding="utf-8")
        # Drops full SHA -> missing + truncated_in_raw
        sum_miss.write_text("2027-01-01T12:00:00Z commit=7f3a91c0 job-alpha-91\n", encoding="utf-8")

        r_nonstrict = subprocess.run([sys.executable, cli, "diff", str(raw_t), str(sum_t)], capture_output=True, text=True)
        j_ns = json.loads(r_nonstrict.stdout)
        assert r_nonstrict.returncode == 0 and j_ns["ok"] is True and j_ns["strict_ok"] is False
        assert "7f3a91c0" in j_ns["truncated_in_raw"]

        r_strict = subprocess.run([sys.executable, cli, "diff", str(raw_t), str(sum_t), "--strict"], capture_output=True, text=True)
        assert r_strict.returncode == 1

        r_miss = subprocess.run([sys.executable, cli, "diff", str(raw_t), str(sum_miss)], capture_output=True, text=True)
        assert r_miss.returncode == 1
    passed += 1

    print(f"DELTA_BRAIN_TESTS_PASSED: {passed}/10")


if __name__ == "__main__":
    run_all_tests()

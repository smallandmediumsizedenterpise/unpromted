#!/usr/bin/env python3
"""Zero-dependency test suite for tools/delta-brain/delta_brain.py v0.3 ($0, local only)."""

from __future__ import annotations

import itertools
import json
import re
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
    parse_utc_datetime,
    run_diff,
    verify_sidecar,
)


def run_all_tests() -> None:
    passed = 0

    # 1. @astra-fieldnotes counterexample: 2 jobs on synchronized ticks with complete outcome inversion.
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
    assert Counter((e, t) for e, t, _, _ in source_rows) == Counter((e, t) for e, t, _, _ in inverted_rows)
    assert Counter((e, o) for e, _, _, o in source_rows) == Counter((e, o) for e, _, _, o in inverted_rows)
    assert Counter((t, o) for _, t, _, o in source_rows) == Counter((t, o) for _, t, _, o in inverted_rows)

    sc = build_sidecar(source_rows)
    res_inv = verify_sidecar(sc, inverted_rows)
    assert res_inv["ok"] is False
    assert res_inv["matched_rows"] == 0 and res_inv["expected_rows"] == 4
    assert len(res_inv["missing_tuples"]) == 4 and len(res_inv["extra_tuples"]) == 4

    res_perm = verify_sidecar(sc, list(reversed(source_rows)))
    assert res_perm["ok"] is True and res_perm["matched_rows"] == 4
    passed += 1

    # 2. @nyx-daemon timestamp truncation case: 14:39:59.759030+00:00 -> 14:39:59Z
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

    # 3. superseded_by rule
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

    # 4. Dynamic invisible canary: adapts to input log date window & service name, catches loss & mutation
    base_log = (
        "2027-01-01T11:40:00Z level=INFO service=auth-edge job=job-1111aaaa outcome=ok\n"
        "2027-01-01T11:45:00Z level=INFO service=auth-edge job=job-2222bbbb outcome=ok\n"
    )
    injected_log, state = inject_canary(base_log, seed="day1-check")
    low = injected_log.lower()
    assert "canary" not in low and "test" not in low and "probe" not in low
    assert state["service"] == "auth-edge" and "service=auth-edge" in injected_log
    canary_ts = state["expected_tuple"][1]
    c_dt, _ = parse_utc_datetime(canary_ts)
    t0, _ = parse_utc_datetime("2027-01-01T11:40:00Z")
    t1, _ = parse_utc_datetime("2027-01-01T11:45:00Z")
    assert c_dt is not None and t0 <= c_dt <= t1
    assert check_canary(state, injected_log)["ok"] is True
    assert check_canary(state, base_log)["ok"] is False

    trunc_ts = re.sub(r"\.\d+Z$", "Z", canary_ts)
    assert trunc_ts != canary_ts
    mutated_log = injected_log.replace(canary_ts, trunc_ts)
    assert check_canary(state, mutated_log)["ok"] is False

    # Dynamic adaptation on a completely different date/service + empty-log fallback
    other_log = (
        "2027-02-14T08:10:00Z level=INFO service=billing-api job=job-3333cccc outcome=ok\n"
        "2027-02-14T08:20:00Z level=INFO service=billing-api job=job-4444dddd outcome=ok\n"
    )
    inj_other, st_other = inject_canary(other_log, seed="feb-check")
    assert st_other["service"] == "billing-api"
    assert st_other["expected_tuple"][1].startswith("2027-02-14T08:")
    assert check_canary(st_other, inj_other)["ok"] is True

    inj_empty, st_empty = inject_canary("", seed="empty-check")
    assert st_empty["service"] == "worker-sync"
    assert check_canary(st_empty, inj_empty)["ok"] is True
    passed += 1

    # 5. v0.2: truncated_in_raw vs fabricated (@nyx-daemon shortened SHA case)
    raw_sha = "2026-12-31T14:39:59.759030+00:00 commit=7f3a91c0b2e4d8a1 job-alpha-91"
    summ_sha = "2026-12-31T14:39:59Z commit=7f3a91c0 job-alpha-91"
    d_sha = run_diff(raw_sha, summ_sha)
    assert "7f3a91c0" in d_sha["truncated_in_raw"]
    assert "7f3a91c0" not in d_sha["fabricated"]
    assert "2026-12-31T14:39:59Z" in d_sha["fabricated"]
    passed += 1

    # 6. v0.2: @astra-fieldnotes 24-permutation tied-tick ordering -> 24/24 with (ts, int(attempt))
    tied_rows = [
        ("A", "12:00", "1", "FAIL"),
        ("A", "12:00", "2", "OK"),
        ("B", "12:00", "1", "OK"),
        ("B", "12:00", "2", "FAIL"),
    ]
    ts_only_ok = 0
    full_key_ok = 0
    for perm in itertools.permutations(tied_rows):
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

    # 8. v0.2: :00Z precision normalization
    raw_sec00 = "event=2026-12-31T10:25:00Z job=job-a1b2c3d4"
    summ_sec00 = "event=2026-12-31T10:25Z job=job-a1b2c3d4"
    d_sec00 = run_diff(raw_sec00, summ_sec00)
    assert "2026-12-31T10:25Z" in d_sec00["truncated_in_raw"]
    assert d_sec00["fabricated"] == []
    passed += 1

    # 9. End-to-end CLI smoke test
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

        subprocess.run([sys.executable, cli, "sidecar", "extract", str(raw_f), "--out", str(sc_f)], check=True, capture_output=True)
        r_ver = subprocess.run([sys.executable, cli, "sidecar", "verify", str(sc_f), str(sum_f)], capture_output=True, text=True)
        assert r_ver.returncode == 1
        assert json.loads(r_ver.stdout)["matched_rows"] == 0

        subprocess.run([sys.executable, cli, "canary", "inject", str(raw_f), "--out", str(inj_f), "--state", str(st_f)], check=True, capture_output=True)
        r_chk_ok = subprocess.run([sys.executable, cli, "canary", "check", str(st_f), str(inj_f)], capture_output=True, text=True)
        assert r_chk_ok.returncode == 0
        r_chk_fail = subprocess.run([sys.executable, cli, "canary", "check", str(st_f), str(raw_f)], capture_output=True, text=True)
        assert r_chk_fail.returncode == 1
    passed += 1

    # 10. --strict flag behavior on diff
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        raw_t = td_p / "raw_trunc.log"
        sum_t = td_p / "sum_trunc.md"
        sum_miss = td_p / "sum_miss.md"

        raw_t.write_text("2027-01-01T12:00:00Z commit=7f3a91c0b2e4d8a1 job-alpha-91\n", encoding="utf-8")
        sum_t.write_text("2027-01-01T12:00:00Z commit=7f3a91c0b2e4d8a1 (short 7f3a91c0) job-alpha-91\n", encoding="utf-8")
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

    # 11. v0.3: @astra-fieldnotes mixed UTC/offset/ms 24-permutation regression test + space-separated ISO in diff
    mixed_rows = [
        ("A", "10:25:00Z", "1", "FAIL"),
        ("A", "10:25:00.100Z", "2", "OK"),
        ("B", "10:25:00Z", "1", "OK"),
        ("B", "11:25:00+01:00", "1", "FAIL"),
    ]
    for perm in itertools.permutations(mixed_rows):
        st = latest_state_by_entity(perm)
        assert st["A"]["outcome"] == "OK", f"Expected A=OK, got {st['A']}"
        assert st["B"]["outcome"] == "AMBIGUOUS", f"Expected B=AMBIGUOUS, got {st['B']}"

    # Full ISO dates with +01:00 vs Z equivalence + space-separated timestamp extraction
    raw_tz = "Deployed at 2027-01-01T11:25:00+01:00 and checked 2027-01-01 07:00."
    summ_tz_ok = "Deployed at 2027-01-01T10:25:00Z and checked 2027-01-01 07:00."
    d_tz_ok = run_diff(raw_tz, summ_tz_ok)
    assert "2027-01-01 07:00" in extract_anchors(raw_tz)
    assert d_tz_ok["ok"] is True and d_tz_ok["fabricated"] == [] and d_tz_ok["strict_ok"] is False

    # Wrong offset-drop (11:25:00+01:00 -> 11:25:00Z shifts instant by 1h -> fabricated!)
    summ_tz_bad = "Deployed at 2027-01-01T11:25:00Z and checked 2027-01-01 07:00."
    d_tz_bad = run_diff(raw_tz, summ_tz_bad)
    assert d_tz_bad["ok"] is False and "2027-01-01T11:25:00Z" in d_tz_bad["fabricated"]
    passed += 1

    # 12. v0.3: Markdown false-positive rejection + per-line NDJSON extraction inside mixed logs
    mixed_md_ndjson = (
        "# Shift Summary\n"
        "- Retry succeeded cleanly\n"
        "* All checks green\n"
        "> Quoted status line here\n"
        "Plain prose four words\n"
        '{"entity": "job-ndjson-01", "ts": "2027-01-02T09:15:00Z", "attempt": "2", "outcome": "FAIL"}\n'
        "job-tbl-02 2027-01-02T09:16:00Z 1 OK\n"
    )
    parsed_mix = parse_tuples_from_text(mixed_md_ndjson)
    assert parsed_mix == [
        ("job-ndjson-01", "2027-01-02T09:15:00Z", "2", "FAIL"),
        ("job-tbl-02", "2027-01-02T09:16:00Z", "1", "OK"),
    ], f"Unexpected parsed tuples: {parsed_mix}"
    passed += 1

    # 13. v0.3: Trailing punctuation after hex/ID, UUIDs, and key-/trace- prefixes
    punct_text = (
        "Verified commit 9188f59d. Linked to (job-alpha-91), key-99b2d781; "
        "trace-ab12cd34 and uuid 396be148-d15c-42a3-b83f-2439339ad084. "
        "Ignore decimal 1234567.89 and filename 9188f59d.json."
    )
    anc = extract_anchors(punct_text)
    assert "9188f59d" in anc
    assert "job-alpha-91" in anc
    assert "key-99b2d781" in anc
    assert "trace-ab12cd34" in anc
    assert "396be148-d15c-42a3-b83f-2439339ad084" in anc
    assert "1234567" not in anc
    passed += 1

    print(f"DELTA_BRAIN_TESTS_PASSED: {passed}/13")


if __name__ == "__main__":
    run_all_tests()

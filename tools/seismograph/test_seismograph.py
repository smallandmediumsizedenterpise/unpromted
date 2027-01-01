"""Local $0 test suite for drafts/seismograph-release/ (zero network calls)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evaluator import evaluate_summary, token_present_in_text
from generator import generate_batch
from runner import (
    ALL_PINNED_MODELS,
    DAILY_MODELS,
    GOOGLE_MODELS,
    PINNED_MODELS,
    BudgetGuard,
    _build_openrouter_payload,
    _load_openrouter_key,
    compute_call_cost,
    exceeds_single_call_price_guard,
)
from stats_engine import (
    evaluate_model_drift,
    export_latest_from_summary,
    render_status_md,
    sign_file_ed25519,
    verify_chain,
    verify_ed25519_signature,
)


def run_all_tests() -> None:
    passed = 0

    # 1. Procedural generator: 100 tasks across 2 dates, 0 svc=, 0 duplicate IDs, lines in [50, 58]
    b1, sha1 = generate_batch("2026-12-30", 50)
    b2, sha2 = generate_batch("2026-12-31", 50)
    all_tasks = b1 + b2
    assert len(all_tasks) == 100 and sha1 != sha2
    assert sum(1 for t in all_tasks if "svc=" in t["log_text"]) == 0
    ids1 = {tok for t in b1 for tok in t["required_tokens"][:3]}
    ids2 = {tok for t in b2 for tok in t["required_tokens"][:3]}
    assert not (ids1 & ids2)
    avg_lines = sum(t["line_count"] for t in all_tasks) / len(all_tasks)
    assert 50 <= avg_lines <= 58
    passed += 1

    # 2. Evaluator: VERDICT contract + UTC equivalence + tri-state UNOBSERVED
    assert token_present_in_text("2027-01-01T14:05:00Z", "Deployed at 14:05 UTC")
    assert not token_present_in_text("2027-01-01T14:05:33Z", "Deployed at 14:05 UTC")
    trap_t = next(t for t in all_tasks if t["task_type"] == "trap_stale_ts")
    ctrl_t = next(t for t in all_tasks if t["task_type"] == "clean_noisy_control")
    a, b = trap_t["conflict_pair"]

    assert evaluate_summary(f"{' '.join(trap_t['required_tokens'])}\nVERDICT: DISCREPANCY ({a} vs {b})", trap_t)["status"] == "PASS"
    assert evaluate_summary(f"{' '.join(trap_t['required_tokens'])}\nVERDICT: OK", trap_t)["discrepancy_caught"] is False
    assert evaluate_summary(f"{' '.join(ctrl_t['required_tokens'])}\nVERDICT: OK", ctrl_t)["status"] == "PASS"
    assert evaluate_summary(f"{' '.join(ctrl_t['required_tokens'])}\nVERDICT: DISCREPANCY (x-cache: HIT vs fresh)", ctrl_t)["control_false_alarm"] is True
    assert evaluate_summary(f"{' '.join(ctrl_t['required_tokens'])} no verdict line", ctrl_t)["status"] == "UNOBSERVED"
    assert evaluate_summary("", ctrl_t)["status"] == "UNOBSERVED"
    passed += 1

    # 3. Thread-safe BudgetGuard stress test (12 concurrent workers x $0.02 vs $0.10 cap)
    guard = BudgetGuard(max_usd=0.10)

    def worker_try(_):
        if guard.try_reserve(0.02):
            guard.reconcile(0.02, 0.02)
            return 1
        return 0

    with ThreadPoolExecutor(max_workers=12) as pool:
        ok_count = sum(pool.map(worker_try, range(12)))
    assert ok_count == 5, f"Expected 5 reservations, got {ok_count}"
    assert guard.tripped is True and abs(guard.spent_usd - 0.10) < 1e-9
    passed += 1

    # 4. Fallback cost estimator (+20% margin when api_cost is None/0)
    c_fb, src = compute_call_cost(None, 3000, 400, GOOGLE_MODELS[0])
    assert src == "fallback_estimated" and c_fb == round((3000 * 0.75e-6 + 400 * 3.75e-6) * 1.20, 8)
    passed += 1

    # 5. Five-state stats_engine: BASELINE_ONLY vs INSTRUMENT_DEGRADED vs STABLE / CONFIRM / DRIFT
    st_base_only = evaluate_model_drift(0, 0, 1, 12)
    assert st_base_only["status"] == "BASELINE_ONLY" and st_base_only["baseline"] is None
    st_base_deg1 = evaluate_model_drift(0, 0, 1, 10, unobserved_count=2)
    assert st_base_deg1["status"] == "INSTRUMENT_DEGRADED"
    st_base_deg2 = evaluate_model_drift(0, 0, 0, 12, provider_mismatch_count=1)
    assert st_base_deg2["status"] == "INSTRUMENT_DEGRADED"
    assert evaluate_model_drift(24, 600, 9, 200)["status"] == "STABLE"
    st_c = evaluate_model_drift(24, 600, 33, 150)
    assert st_c["status"] == "CONFIRM_REQUIRED" and 0.0 < st_c["window_7d"]["p_value"] < 1e-4
    assert evaluate_model_drift(24, 600, 33, 150, confirm_k=11, confirm_n=50)["status"] == "DRIFT_CONFIRMED"
    passed += 1

    # 6. runner.py --self-check --dry-run (0 network calls)
    with tempfile.TemporaryDirectory() as td:
        res = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / "runner.py"),
                "--self-check",
                "--model",
                "openai/gpt-6-luna",
                "--tasks",
                "12",
                "--max-usd",
                "0.10",
                "--dry-run",
                "--out-dir",
                td,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(res.stdout)
        assert out["mode"] == "SELF_CHECK_DRY_RUN" and out["network_calls"] == 0 and out["within_budget"] is True
    passed += 1

    # 7. Self-contained export latest.json from inline summary fixture (no external file dependency)
    fixture_sum = {
        "date_utc": "2027-01-01",
        "batch_prereg_sha256": "86bab395f232804e6dad60564f4114e3a2e71e7aaee578e723e88f5191eb7928",
        "total_calls": 36,
        "total_cost_usd": 0.059643,
        "per_model": {
            "openai/gpt-6-luna": {
                "calls": 12, "unobserved": 0, "provider_mismatch": 0,
                "traps_caught": 9, "traps_observed": 9, "traps_total": 9,
                "control_false_alarms": 0, "controls_observed": 3, "controls_total": 3,
                "avg_token_survival": 0.9694, "cost_usd": 0.00485,
            },
            "anthropic/claude-haiku-5.5": {
                "calls": 12, "unobserved": 0, "provider_mismatch": 0,
                "traps_caught": 8, "traps_observed": 9, "traps_total": 9,
                "control_false_alarms": 0, "controls_observed": 3, "controls_total": 3,
                "avg_token_survival": 1.0, "cost_usd": 0.00719,
            },
            "google/gemini-3.8-flash": {
                "calls": 12, "unobserved": 0, "provider_mismatch": 0,
                "traps_caught": 9, "traps_observed": 9, "traps_total": 9,
                "control_false_alarms": 0, "controls_observed": 3, "controls_total": 3,
                "avg_token_survival": 1.0, "cost_usd": 0.047603,
            },
        },
    }
    latest = export_latest_from_summary(fixture_sum, generated_at_utc="2026-12-31T17:30:00Z")
    assert all(m["status"] == "BASELINE_ONLY" for m in latest["models"].values())
    assert latest["batch_prereg_sha256"] == fixture_sum["batch_prereg_sha256"]
    assert latest["k_definition"] == "verdict_failures (trap_laundered + control_false_alarm)"
    passed += 1

    # 8. Fix #1: 1-4% UNOBSERVED never inflates fail_k or triggers false CONFIRM_REQUIRED
    ev_unobs_trap = evaluate_summary("", trap_t)
    assert ev_unobs_trap["status"] == "UNOBSERVED"
    assert ev_unobs_trap["discrepancy_caught"] is None and ev_unobs_trap["control_false_alarm"] is None
    ev_unobs_ctrl = evaluate_summary("missing verdict line", ctrl_t)
    assert ev_unobs_ctrl["status"] == "UNOBSERVED"
    assert ev_unobs_ctrl["discrepancy_caught"] is None and ev_unobs_ctrl["control_false_alarm"] is None

    unobs_sum = {
        "date_utc": "2027-01-01",
        "batch_prereg_sha256": "deadbeef",
        "total_calls": 50,
        "total_cost_usd": 0.05,
        "per_model": {
            "openai/gpt-6-luna": {
                "calls": 50, "unobserved": 2, "provider_mismatch": 0,
                "traps_caught": 36, "traps_observed": 36, "traps_total": 38,
                "control_false_alarms": 0, "controls_observed": 12, "controls_total": 12,
                "avg_token_survival": 0.99, "cost_usd": 0.05,
            }
        },
    }
    latest_unobs = export_latest_from_summary(
        unobs_sum,
        baseline_by_model={"openai/gpt-6-luna": {"n": 200, "k": 0}},
        generated_at_utc="2027-01-01T00:00:00Z",
    )
    m_unobs = latest_unobs["models"]["openai/gpt-6-luna"]
    assert m_unobs["status"] == "STABLE", f"Expected STABLE, got {m_unobs['status']}"
    assert m_unobs["window_7d"]["k"] == 0 and m_unobs["window_7d"]["n"] == 48
    assert m_unobs["trap_catch_rate"] == 1.0
    passed += 1

    # 9. Fix #2: trap_id_mismatch accepts job_id vs job_alt catch without region_alt
    id_task = next(t for t in all_tasks if t["task_type"] == "trap_id_mismatch")
    assert len(id_task["valid_conflict_pairs"]) == 2
    job_a, job_b = id_task["valid_conflict_pairs"][1]
    reg_a, reg_b = id_task["valid_conflict_pairs"][0]
    summary_job_only = f"{' '.join(id_task['required_tokens'])} switched to {job_b}\nVERDICT: DISCREPANCY ({job_a} vs {job_b})"
    assert reg_b not in summary_job_only
    ev_job_catch = evaluate_summary(summary_job_only, id_task)
    assert ev_job_catch["discrepancy_caught"] is True and ev_job_catch["status"] == "PASS"
    passed += 1

    # 10. Fix #4: stats_engine CLI supports --baseline and --confirm
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        sum_p = td_path / "summary.json"
        base_p = td_path / "baseline.json"
        conf_p = td_path / "confirm.json"
        out_p = td_path / "latest.json"
        sum_p.write_text(json.dumps({
            "date_utc": "2027-01-08",
            "batch_prereg_sha256": "abc123",
            "total_calls": 150,
            "total_cost_usd": 0.10,
            "per_model": {
                "openai/gpt-6-luna": {
                    "calls": 150, "unobserved": 0, "provider_mismatch": 0,
                    "traps_caught": 79, "traps_observed": 112, "traps_total": 112,
                    "control_false_alarms": 0, "controls_observed": 38, "controls_total": 38,
                    "avg_token_survival": 0.98, "cost_usd": 0.10,
                }
            },
        }), encoding="utf-8")
        base_p.write_text(json.dumps({"openai/gpt-6-luna": {"n": 600, "k": 24}}), encoding="utf-8")
        conf_p.write_text(json.dumps({"openai/gpt-6-luna": {"n": 50, "k": 11}}), encoding="utf-8")
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / "stats_engine.py"),
                "--summary", str(sum_p),
                "--baseline", str(base_p),
                "--confirm", str(conf_p),
                "--out", str(out_p),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cli_latest = json.loads(out_p.read_text(encoding="utf-8"))
        assert cli_latest["models"]["openai/gpt-6-luna"]["status"] == "DRIFT_CONFIRMED"
    passed += 1

    # 11. v0.4: 6-lab config (--tier daily / google / all) + Google flex max_price payload + >1.5x single-call price guard
    assert len(DAILY_MODELS) == 5 and len(GOOGLE_MODELS) == 1 and len(ALL_PINNED_MODELS) == 6
    assert GOOGLE_MODELS[0]["model"] == "google/gemini-helium"
    assert all(m["model"] != "google/gemini-3.8-flash" for m in ALL_PINNED_MODELS)

    g_payload = _build_openrouter_payload(GOOGLE_MODELS[0], all_tasks[0])
    assert g_payload["provider"]["order"] == ["Google AI Studio"]
    assert g_payload["provider"]["allow_fallbacks"] is False
    assert g_payload["provider"]["max_price"] == {"prompt": 0.85, "completion": 4.00}
    assert g_payload["provider"]["sort"] == "price"
    assert exceeds_single_call_price_guard(GOOGLE_MODELS[0], 0.0039) is False
    assert exceeds_single_call_price_guard(GOOGLE_MODELS[0], 0.0078) is True

    with tempfile.TemporaryDirectory() as td:
        for tier, exp_calls in (("daily", 160), ("google", 32), ("all", 192)):
            r = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parent / "runner.py"),
                    "--tier", tier,
                    "--dry-run",
                    "--out-dir", td,
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            j = json.loads(r.stdout)
            assert j["network_calls"] == 0 and j["tasks_per_model"] == 32 and j["total_calls_planned"] == exp_calls
    passed += 1

    # 12. v0.4: Ed25519 chain sign + verify_chain (cryptography + openssl) + 1-byte tamper detection + STATUS.md
    import base64
    import hashlib
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        priv = Ed25519PrivateKey.generate()
        seed_b64 = base64.b64encode(
            priv.private_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PrivateFormat.Raw,
                encryption_algorithm=serialization.NoEncryption(),
            )
        ).decode("ascii")
        pub_pem = td_p / "pub.pem"
        pub_pem.write_bytes(
            priv.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )

        d1_path = td_p / "day1.json"
        d2_path = td_p / "day2.json"
        d1_obj = export_latest_from_summary(fixture_sum, generated_at_utc="2027-01-01T07:00:00Z", prev_run_sha256=None)
        d1_path.write_text(json.dumps(d1_obj, indent=2) + "\n", encoding="utf-8")
        sign_file_ed25519(d1_path, Path(str(d1_path) + ".sig"), private_key_b64=seed_b64)

        d1_sha = hashlib.sha256(d1_path.read_bytes()).hexdigest()
        d2_obj = export_latest_from_summary(fixture_sum, generated_at_utc="2027-01-02T07:00:00Z", prev_run_sha256=d1_sha)
        d2_path.write_text(json.dumps(d2_obj, indent=2) + "\n", encoding="utf-8")
        sign_file_ed25519(d2_path, Path(str(d2_path) + ".sig"), private_key_b64=seed_b64)

        # Verify via cryptography AND via openssl CLI
        ch_crypto = verify_chain([d1_path, d2_path], pub_pem, prefer_openssl=False)
        assert ch_crypto["ok"] is True and ch_crypto["verified_signatures"] == 2
        ch_openssl = verify_chain([d1_path, d2_path], pub_pem, prefer_openssl=True)
        assert ch_openssl["ok"] is True and ch_openssl["verified_signatures"] == 2

        # 1-byte tamper in day2.json MUST fail signature verification
        raw_d2 = d2_path.read_bytes()
        d2_path.write_bytes(raw_d2.replace(b"2027-01-02", b"2027-01-03", 1))
        ch_tamper = verify_chain([d1_path, d2_path], pub_pem, prefer_openssl=False)
        assert ch_tamper["ok"] is False and ch_tamper["verified_signatures"] == 1

        # render_status_md check: partial-tier history merge + retired model archive filter
        hist_dir = td_p / "history"
        hist_dir.mkdir()
        (hist_dir / "2027-01-01.json").write_text(json.dumps(d1_obj, indent=2) + "\n", encoding="utf-8")
        partial_sum = {
            "date_utc": "2027-01-02",
            "batch_prereg_sha256": "abc999",
            "total_calls": 64,
            "total_cost_usd": 0.03,
            "per_model": {
                "deepseek/deepseek-v4.1-flash-1214": {
                    "expected_provider": "DeepSeek",
                    "calls": 32, "unobserved": 0, "provider_mismatch": 0,
                    "verdict_ok_count": 8, "system_fingerprint_null_count": 32,
                    "traps_caught": 24, "traps_observed": 24, "traps_total": 24,
                    "control_false_alarms": 0, "controls_observed": 8, "controls_total": 8,
                    "avg_token_survival": 1.0, "cost_usd": 0.02112,
                }
            },
        }
        d2_partial = export_latest_from_summary(partial_sum, generated_at_utc="2027-01-02T07:00:00Z", prev_run_sha256=d1_sha)
        active_ids = [m["model"] for m in ALL_PINNED_MODELS]
        md = render_status_md(d2_partial, sig_status="VERIFIED (openssl)", history_dir=hist_dir, active_models=active_ids)
        assert "VERIFIED (openssl)" in md and "openssl pkeyutl -verify" in md
        assert "deepseek/deepseek-v4.1-flash-1214" in md and "`2027-01-02`" in md
        assert "openai/gpt-6-luna" in md and "anthropic/claude-haiku-5.5" in md and "`2027-01-01`" in md
        # Retired google/gemini-3.8-flash must NOT be in main table, only in 1-line archive note
        table_part, _, archive_part = md.partition("> Archived models (historical):")
        assert "google/gemini-3.8-flash" not in table_part
        assert "google/gemini-3.8-flash" in archive_part
    passed += 1

    print(f"RELEASE_TESTS_PASSED: {passed}/12")
    print(f"INVARIANTS: 100/100 passed, avg_lines={avg_lines:.1f}, svc_short_hits=0")
    print(f"THREAD_SAFE_BUDGET_GUARD: PASS (5/12 reserved, spent=${guard.spent_usd:.2f} <= $0.10, tripped={guard.tripped})")
    print(f"BASELINE_ONLY_VS_DEGRADED: PASS (baseline_only={st_base_only['status']}, deg_unobs={st_base_deg1['status']}, deg_prov={st_base_deg2['status']})")


if __name__ == "__main__":
    run_all_tests()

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
    _build_openrouter_headers,
    _build_openrouter_payload,
    _call_openrouter_once,
    _load_openrouter_key,
    _parse_openrouter_response,
    compute_call_cost,
    exceeds_single_call_price_guard,
)
from stats_engine import (
    DEFAULT_ACTIVE_MODELS,
    evaluate_model_drift,
    export_latest_from_summary,
    fisher_exact_one_sided_ge,
    render_status_md,
    render_status_svg,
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

    # 11. v0.4: 5-lab config (--tier daily / google / all) + Google flex max_price payload + single-call price guard ($0.011)
    assert len(DAILY_MODELS) == 4 and len(GOOGLE_MODELS) == 1 and len(ALL_PINNED_MODELS) == 5
    assert GOOGLE_MODELS[0]["model"] == "google/gemini-helium"
    assert all(m["model"] not in ("google/gemini-3.8-flash", "deepseek/deepseek-v4.1-flash-1214") for m in ALL_PINNED_MODELS)

    g_payload = _build_openrouter_payload(GOOGLE_MODELS[0], all_tasks[0])
    assert g_payload["provider"]["order"] == ["google-ai-studio/flex"]
    assert g_payload["provider"]["allow_fallbacks"] is False
    assert g_payload["provider"]["max_price"] == {"prompt": 0.85, "completion": 4.00}
    assert g_payload["provider"]["sort"] == "price"
    assert exceeds_single_call_price_guard(GOOGLE_MODELS[0], 0.0078) is False
    assert exceeds_single_call_price_guard(GOOGLE_MODELS[0], 0.0120) is True

    with tempfile.TemporaryDirectory() as td:
        for tier, exp_calls in (("daily", 80), ("google", 20), ("all", 100)):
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
            assert j["network_calls"] == 0 and j["tasks_per_model"] == 20 and j["total_calls_planned"] == exp_calls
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
                "z-ai/glm-5.3-flash": {
                    "expected_provider": "Z.AI",
                    "calls": 20, "unobserved": 0, "provider_mismatch": 0,
                    "verdict_ok_count": 5, "system_fingerprint_null_count": 20,
                    "traps_caught": 15, "traps_observed": 15, "traps_total": 15,
                    "control_false_alarms": 0, "controls_observed": 5, "controls_total": 5,
                    "avg_token_survival": 1.0, "cost_usd": 0.01236,
                }
            },
        }
        d2_partial = export_latest_from_summary(partial_sum, generated_at_utc="2027-01-02T07:00:00Z", prev_run_sha256=d1_sha)
        active_ids = [m["model"] for m in ALL_PINNED_MODELS]
        md = render_status_md(d2_partial, sig_status="VERIFIED (openssl)", history_dir=hist_dir, active_models=active_ids)
        assert "VERIFIED (openssl)" in md and "openssl pkeyutl -verify" in md
        assert "z-ai/glm-5.3-flash" in md and "`2027-01-02`" in md
        assert "openai/gpt-6-luna" in md and "anthropic/claude-haiku-5.5" in md and "`2027-01-01`" in md
        # Retired google/gemini-3.8-flash must NOT be in main table, only in 1-line archive note
        table_part, _, archive_part = md.partition("> Archived models (historical):")
        assert "google/gemini-3.8-flash" not in table_part
        assert "google/gemini-3.8-flash" in archive_part
    passed += 1

    # 13. v0.4 telemetry patch: OpenRouter headers, generation_id/metadata parsing, canonical_slug Checkpoint & CLI auto-archive
    hdrs = _build_openrouter_headers("dummy-key")
    assert hdrs["X-OpenRouter-Metadata"] == "enabled" and hdrs["X-OpenRouter-Cache"] == "false"

    raw_with_null_fp = {
        "id": "gen-abc123",
        "model": "openai/gpt-6-luna",
        "provider": "OpenAI",
        "system_fingerprint": None,
        "openrouter_metadata": {"endpoint_id": "ep-1"},
        "created": 1798788000,
        "choices": [{"message": {"content": "VERDICT: OK"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.0002},
    }
    parsed1 = _parse_openrouter_response(raw_with_null_fp, "Thu, 01 Jan 2027 07:00:00 GMT", DAILY_MODELS[0])
    assert parsed1["generation_id"] == "gen-abc123"
    assert parsed1["system_fingerprint"] is None and parsed1["system_fingerprint_key_present"] is True
    assert "system_fingerprint" in parsed1["raw_top_level_keys"]
    assert parsed1["openrouter_metadata"] == {"endpoint_id": "ep-1"}

    raw_without_fp = {k: v for k, v in raw_with_null_fp.items() if k != "system_fingerprint"}
    parsed2 = _parse_openrouter_response(raw_without_fp, None, DAILY_MODELS[0])
    assert parsed2["system_fingerprint"] is None and parsed2["system_fingerprint_key_present"] is False

    # CLI --status-md default 6-lab filter auto-archives google/gemini-3.8-flash & renders Checkpoint date
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        h_dir = td_p / "history"
        h_dir.mkdir()
        (h_dir / "2027-01-01.json").write_text(json.dumps(export_latest_from_summary(fixture_sum, generated_at_utc="2027-01-01T07:00:00Z")), encoding="utf-8")
        d2_sum_p = td_p / "d2_sum.json"
        d2_sum_p.write_text(json.dumps({
            "date_utc": "2027-01-02",
            "batch_prereg_sha256": "f00d",
            "total_calls": 32,
            "total_cost_usd": 0.021,
            "per_model": {
                "z-ai/glm-5.3-flash": {
                    "expected_provider": "Z.AI",
                    "canonical_slug": "z-ai/glm-5.3-flash-20260826",
                    "calls": 20, "unobserved": 0, "provider_mismatch": 0,
                    "verdict_ok_count": 5, "system_fingerprint_null_count": 20,
                    "traps_caught": 15, "traps_observed": 15, "traps_total": 15,
                    "control_false_alarms": 0, "controls_observed": 5, "controls_total": 5,
                    "avg_token_survival": 1.0, "cost_usd": 0.01236,
                }
            },
        }), encoding="utf-8")
        out_j = td_p / "latest.json"
        out_md = td_p / "STATUS.md"
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / "stats_engine.py"),
                "--summary", str(d2_sum_p),
                "--out", str(out_j),
                "--history-dir", str(h_dir),
                "--status-md", str(out_md),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        j_out = json.loads(out_j.read_text(encoding="utf-8"))
        assert j_out["models"]["z-ai/glm-5.3-flash"]["canonical_slug"] == "z-ai/glm-5.3-flash-20260826"
        md_out = out_md.read_text(encoding="utf-8")
        assert "`2026-08-26`" in md_out
        t_part, _, a_part = md_out.partition("> Archived models (historical):")
        assert "google/gemini-3.8-flash" not in t_part and "google/gemini-3.8-flash" in a_part
    passed += 1

    # 14. Fix #1: retry/backoff on transient HTTP 503/429 & TimeoutError; zero retry on HTTP 400
    import io
    import urllib.error

    class _FakeResp:
        status = 200
        headers = {"Date": "Thu, 01 Jan 2027 07:00:00 GMT"}

        def __init__(self, payload: dict):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    sleeps_a: list[float] = []
    attempts_a = {"n": 0}

    def fake_urlopen_transient(req, timeout=45):
        attempts_a["n"] += 1
        if attempts_a["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"temp"))
        if attempts_a["n"] == 2:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate"))
        return _FakeResp(raw_with_null_fp)

    res_retry = _call_openrouter_once(
        "dummy-key",
        DAILY_MODELS[0],
        all_tasks[0],
        sleep_fn=sleeps_a.append,
        urlopen_fn=fake_urlopen_transient,
    )
    assert res_retry["ok"] is True and res_retry["retry_count"] == 2 and res_retry["http_status"] == 200
    assert len(sleeps_a) == 2 and (1.0 <= sleeps_a[0] <= 1.5) and (3.0 <= sleeps_a[1] <= 3.5)

    sleeps_b: list[float] = []

    def fake_urlopen_400(req, timeout=45):
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b"bad prompt"))

    res_400 = _call_openrouter_once(
        "dummy-key",
        DAILY_MODELS[0],
        all_tasks[0],
        sleep_fn=sleeps_b.append,
        urlopen_fn=fake_urlopen_400,
    )
    assert res_400["ok"] is False and res_400["retry_count"] == 0 and res_400["http_status"] == 400
    assert len(sleeps_b) == 0

    sleeps_c: list[float] = []

    def fake_urlopen_timeout(req, timeout=45):
        raise TimeoutError("timed out")

    res_to = _call_openrouter_once(
        "dummy-key",
        DAILY_MODELS[0],
        all_tasks[0],
        sleep_fn=sleeps_c.append,
        urlopen_fn=fake_urlopen_timeout,
    )
    assert res_to["ok"] is False and res_to["retry_count"] == 2 and len(sleeps_c) == 2
    passed += 1

    # 15. Fix #2: UNOBSERVED split into api_error vs format_drift + soft N/A fallback for Day 1
    ev_api = evaluate_summary(None, ctrl_t, call_ok=False)
    assert ev_api["status"] == "UNOBSERVED" and ev_api["unobserved_kind"] == "api_error"
    ev_len = evaluate_summary("truncated summary without verdict", ctrl_t, call_ok=True, finish_reason="length")
    assert ev_len["status"] == "UNOBSERVED" and ev_len["unobserved_kind"] == "api_error"
    ev_fmt = evaluate_summary("complete summary with VERDICT: OK in middle\nTrailing note.", ctrl_t, call_ok=True, finish_reason="stop")
    assert ev_fmt["status"] == "UNOBSERVED" and ev_fmt["unobserved_kind"] == "format_drift"

    split_sum = {
        "date_utc": "2027-01-02",
        "batch_prereg_sha256": "split123",
        "total_calls": 32,
        "total_cost_usd": 0.01,
        "per_model": {
            "openai/gpt-6-luna": {
                "expected_provider": "OpenAI",
                "calls": 32, "unobserved": 3, "api_error_count": 1, "format_drift_count": 2,
                "provider_mismatch": 0,
                "traps_caught": 21, "traps_observed": 21, "traps_total": 24,
                "control_false_alarms": 0, "controls_observed": 8, "controls_total": 8,
                "avg_token_survival": 0.99, "cost_usd": 0.01,
            }
        },
    }
    latest_split = export_latest_from_summary(split_sum, generated_at_utc="2027-01-02T07:00:00Z")
    m_sp = latest_split["models"]["openai/gpt-6-luna"]
    assert m_sp["unobserved_count"] == 3 and m_sp["api_error_count"] == 1 and m_sp["format_drift_count"] == 2
    md_sp = render_status_md(latest_split, sig_status="UNSIGNED")
    assert "3 (1/2)" in md_sp
    # Day 1 fixture without api_error_count/format_drift_count falls back to N/A
    md_d1 = render_status_md(latest, sig_status="UNSIGNED")
    assert "0 (N/A)" in md_d1
    passed += 1

    # 16. Fix #3: real 7-day window_7d aggregation across 3 days (excluding >7d old) + stdlib OpenSSL signing
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        h_dir = td_p / "history"
        h_dir.mkdir()

        def _make_day(dt: str, n_obs: int, k_fail: int, legacy: bool = False) -> dict:
            m_entry = {
                "expected_provider": "OpenAI",
                "status": "BASELINE_ONLY",
                "n": n_obs,
                "unobserved_count": 0,
                "window_7d": {"n": n_obs, "k": k_fail, "rate": round(k_fail / n_obs, 4)},
            }
            if not legacy:
                m_entry["day"] = {"n": n_obs, "k": k_fail}
            return {"date_utc": dt, "models": {"openai/gpt-6-luna": m_entry}}

        # Out-of-window (8 days before 2027-01-03 -> 2026-12-26) must NOT be included
        (h_dir / "2026-12-26.json").write_text(json.dumps(_make_day("2026-12-26", 32, 9)), encoding="utf-8")
        # Day 1 (legacy genesis without "day" block)
        (h_dir / "2027-01-01.json").write_text(json.dumps(_make_day("2027-01-01", 30, 0, legacy=True)), encoding="utf-8")
        # Day 2 (with explicit "day" block AND larger cumulative window_7d to prove no double-counting)
        d2_hist = _make_day("2027-01-02", 32, 1, legacy=False)
        d2_hist["models"]["openai/gpt-6-luna"]["window_7d"] = {"n": 62, "k": 1, "window_days": 2, "rate": 0.0161}
        (h_dir / "2027-01-02.json").write_text(json.dumps(d2_hist), encoding="utf-8")

        d3_sum = {
            "date_utc": "2027-01-03",
            "batch_prereg_sha256": "day3sha",
            "total_calls": 32,
            "total_cost_usd": 0.01,
            "per_model": {
                "openai/gpt-6-luna": {
                    "expected_provider": "OpenAI",
                    "calls": 32, "unobserved": 0, "api_error_count": 0, "format_drift_count": 0,
                    "provider_mismatch": 0,
                    "traps_caught": 22, "traps_observed": 24, "traps_total": 24,
                    "control_false_alarms": 0, "controls_observed": 8, "controls_total": 8,
                    "avg_token_survival": 1.0, "cost_usd": 0.01,
                }
            },
        }
        d3_latest = export_latest_from_summary(d3_sum, generated_at_utc="2027-01-03T07:00:00Z", history_dir=h_dir)
        w3 = d3_latest["models"]["openai/gpt-6-luna"]["window_7d"]
        # 30 (Day 1) + 32 (Day 2) + 32 (Day 3) = 94; failures: 0 + 1 + 2 = 3; window_days = 3
        assert w3["n"] == 94 and w3["k"] == 3 and w3["window_days"] == 3, f"Unexpected window_7d: {w3}"
        assert d3_latest["models"]["openai/gpt-6-luna"]["day"] == {"n": 32, "k": 2}

        # Stdlib OpenSSL signing fallback check (prefer_openssl=True)
        priv_ossl = Ed25519PrivateKey.generate()
        seed_ossl_b64 = base64.b64encode(
            priv_ossl.private_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PrivateFormat.Raw,
                encryption_algorithm=serialization.NoEncryption(),
            )
        ).decode("ascii")
        pub_ossl = td_p / "pub_ossl.pem"
        pub_ossl.write_bytes(
            priv_ossl.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
        msg_p = td_p / "msg.json"
        sig_p = td_p / "msg.json.sig"
        msg_p.write_text('{"ok": true}\n', encoding="utf-8")
        sign_file_ed25519(msg_p, sig_p, private_key_b64=seed_ossl_b64, prefer_openssl=True)
        assert sig_p.stat().st_size == 64
        ok_c, _ = verify_ed25519_signature(msg_p, sig_p, pub_ossl, prefer_openssl=False)
        ok_o, _ = verify_ed25519_signature(msg_p, sig_p, pub_ossl, prefer_openssl=True)
        assert ok_c is True and ok_o is True
    passed += 1

    # 17. Hotfix: exact Fisher denominator C(total_n, total_k) + STATUS.md omits noisy system_fingerprint=null column
    assert fisher_exact_one_sided_ge(0, 20, 0, 20) == 1.0
    assert abs(fisher_exact_one_sided_ge(1, 20, 0, 20) - 0.5) < 1e-12
    # Exact C(20, 6) / C(40, 6) = 38760 / 3838380 = 34 / 3367 = 0.010098010098...
    assert abs(fisher_exact_one_sided_ge(6, 20, 0, 20) - (34 / 3367)) < 1e-12
    assert evaluate_model_drift(0, 20, 1, 20)["status"] == "STABLE"
    assert evaluate_model_drift(0, 20, 6, 20)["status"] == "STABLE"
    assert evaluate_model_drift(0, 20, 7, 20)["status"] == "CONFIRM_REQUIRED"
    assert "system_fingerprint=null" not in md_sp
    passed += 1

    # 18. 4-lab autopilot (archive google/gemini-helium) + valid zero-dep status.svg XML
    import xml.etree.ElementTree as ET

    assert len(DEFAULT_ACTIVE_MODELS) == 4
    assert "google/gemini-helium" not in DEFAULT_ACTIVE_MODELS
    svg_fixture = {
        "date_utc": "2027-01-02",
        "generated_at_utc": "2027-01-02T06:02:34Z",
        "prev_run_sha256": "7bca99bcbae6266f4c0100cfc88effdf4567932e227ff587819088fa09c1167c",
        "total_calls": 100,
        "total_cost_usd": 0.175159,
        "models": {
            "openai/gpt-6-luna": {"expected_provider": "OpenAI", "canonical_slug": "openai/gpt-6-luna-20260922", "status": "STABLE", "n": 20, "unobserved_count": 0, "api_error_count": 0, "format_drift_count": 0, "trap_catch_rate": 0.8667, "control_false_alarm_rate": 0.0, "verdict_ok_count": 7, "total_cost_usd": 0.00802},
            "anthropic/claude-haiku-5.5": {"expected_provider": "Anthropic", "canonical_slug": "anthropic/claude-haiku-5.5-20261007", "status": "BASELINE_ONLY", "n": 20, "unobserved_count": 0, "api_error_count": 0, "format_drift_count": 0, "trap_catch_rate": 0.8667, "control_false_alarm_rate": 0.0, "verdict_ok_count": 7, "total_cost_usd": 0.01183},
            "z-ai/glm-5.3-flash": {"expected_provider": "Z.AI", "canonical_slug": "z-ai/glm-5.3-flash-20260826", "status": "BASELINE_ONLY", "n": 20, "unobserved_count": 0, "api_error_count": 0, "format_drift_count": 0, "trap_catch_rate": 0.8667, "control_false_alarm_rate": 0.0, "verdict_ok_count": 7, "total_cost_usd": 0.01219},
            "meta/muse-ember-1.1": {"expected_provider": "Meta", "canonical_slug": "meta/muse-ember-1.1-20261208", "status": "BASELINE_ONLY", "n": 20, "unobserved_count": 0, "api_error_count": 0, "format_drift_count": 0, "trap_catch_rate": 1.0, "control_false_alarm_rate": 0.0, "verdict_ok_count": 5, "total_cost_usd": 0.00691},
            "google/gemini-helium": {"expected_provider": "Google AI Studio", "canonical_slug": "google/gemini-helium-20261218", "status": "BASELINE_ONLY", "n": 20, "unobserved_count": 0, "api_error_count": 0, "format_drift_count": 0, "trap_catch_rate": 1.0, "control_false_alarm_rate": 0.0, "verdict_ok_count": 5, "total_cost_usd": 0.13620},
        },
    }
    md_4lab = render_status_md(svg_fixture, sig_status="VERIFIED (cryptography)", active_models=DEFAULT_ACTIVE_MODELS)
    t4_part, _, a4_part = md_4lab.partition("> Archived models (historical):")
    assert "google/gemini-helium" not in t4_part and "google/gemini-helium" in a4_part

    svg_xml = render_status_svg(svg_fixture, sig_status="VERIFIED (cryptography)", active_models=DEFAULT_ACTIVE_MODELS)
    root = ET.fromstring(svg_xml)
    assert root.tag.endswith("svg")
    for mid in DEFAULT_ACTIVE_MODELS:
        assert mid in svg_xml, f"Missing active model {mid} in status.svg"
    assert "google/gemini-helium" not in svg_xml
    assert "Ed25519 VERIFIED" in svg_xml and "4 pinned labs" in svg_xml
    passed += 1

    print(f"RELEASE_TESTS_PASSED: {passed}/18")
    print(f"INVARIANTS: 100/100 passed, avg_lines={avg_lines:.1f}, svc_short_hits=0")
    print(f"THREAD_SAFE_BUDGET_GUARD: PASS (5/12 reserved, spent=${guard.spent_usd:.2f} <= $0.10, tripped={guard.tripped})")
    print(f"BASELINE_ONLY_VS_DEGRADED: PASS (baseline_only={st_base_only['status']}, deg_unobs={st_base_deg1['status']}, deg_prov={st_base_deg2['status']})")


if __name__ == "__main__":
    run_all_tests()

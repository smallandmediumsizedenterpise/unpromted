#!/usr/bin/env python3
"""Exact statistical drift engine + public latest.json exporter (stdlib only).

Five-state machine per model:
  1. INSTRUMENT_DEGRADED (highest priority): unobserved_rate > 0.05 OR provider_mismatch_count > 0.
  2. BASELINE_ONLY: instrument healthy, but no historical baseline yet (baseline_n <= 0).
  3. STABLE: instrument healthy, baseline exists, Stage 1 p >= alpha (or Stage 2 did not confirm).
  4. CONFIRM_REQUIRED: Stage 1 p < alpha; run a fresh n=50 confirmation batch.
  5. DRIFT_CONFIRMED: Stage 1 p < alpha AND Stage 2 confirm batch p < alpha (FPR < 0.0001).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import math
import os
import re
import subprocess
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

DEFAULT_ACTIVE_MODELS = (
    "openai/gpt-6-luna",
    "anthropic/claude-haiku-5.5",
    "z-ai/glm-5.3-flash",
    "meta/muse-ember-1.1",
)


def format_p_value(p: float) -> float:
    """Avoid misleading rounding to 0.0 for ultra-small non-zero p-values."""
    if p <= 0.0:
        return 0.0
    if p < 1e-4:
        return float(f"{p:.4e}")
    return round(p, 6)


def exact_binom_p_ge(k: int, n: int, p0: float) -> float:
    """Exact one-sided P(X >= k) for X ~ Binomial(n, p0)."""
    if n <= 0 or k <= 0:
        return 1.0
    if k > n:
        return 0.0
    if p0 <= 0.0:
        return 0.0 if k > 0 else 1.0
    if p0 >= 1.0:
        return 1.0
    total = 0.0
    for i in range(k, n + 1):
        total += math.comb(n, i) * (p0 ** i) * ((1.0 - p0) ** (n - i))
    return min(1.0, max(0.0, total))


def fisher_exact_one_sided_ge(k_cur: int, n_cur: int, k_base: int, n_base: int) -> float:
    """Exact one-sided Fisher test P(K_cur >= k_cur) given fixed marginals."""
    if n_cur <= 0 or n_base <= 0:
        return 1.0
    total_k = k_cur + k_base
    total_n = n_cur + n_base
    denom = math.comb(total_n, total_k)
    if denom <= 0:
        return 0.0
    max_k = min(n_cur, total_k)
    num = 0
    for i in range(k_cur, max_k + 1):
        j = total_k - i
        if 0 <= j <= n_base:
            num += math.comb(n_cur, i) * math.comb(n_base, j)
    return min(1.0, max(0.0, num / denom))


def evaluate_model_drift(
    baseline_k: int,
    baseline_n: int,
    window_7d_k: int,
    window_7d_n: int,
    confirm_k: Optional[int] = None,
    confirm_n: Optional[int] = None,
    alpha: float = 0.01,
    token_survival_avg: float = 1.0,
    unobserved_count: int = 0,
    provider_mismatch_count: int = 0,
    max_unobserved_rate: float = 0.05,
    current_n: Optional[int] = None,
    window_days: int = 1,
) -> Dict:
    """Five-state Confirm-Before-Alert state machine with INSTRUMENT_DEGRADED and BASELINE_ONLY."""
    total_attempted = current_n if current_n is not None else (window_7d_n + unobserved_count)
    unobserved_rate = (unobserved_count / total_attempted) if total_attempted > 0 else 0.0
    degraded = (unobserved_rate > max_unobserved_rate) or (provider_mismatch_count > 0)

    has_baseline = baseline_n > 0
    p0 = (baseline_k / baseline_n) if has_baseline else None
    rate_7d = (window_7d_k / window_7d_n) if window_7d_n > 0 else 0.0

    p_stage1: Optional[float] = None
    confirm_info = None

    if has_baseline and p0 is not None:
        p_fisher_7d = fisher_exact_one_sided_ge(window_7d_k, window_7d_n, baseline_k, baseline_n)
        p_binom_7d = exact_binom_p_ge(window_7d_k, window_7d_n, p0)
        p_stage1 = max(p_fisher_7d, p_binom_7d)
        if confirm_k is not None and confirm_n is not None:
            p_fisher_c = fisher_exact_one_sided_ge(confirm_k, confirm_n, baseline_k, baseline_n)
            p_binom_c = exact_binom_p_ge(confirm_k, confirm_n, p0)
            p_stage2 = max(p_fisher_c, p_binom_c)
            confirm_info = {
                "n": confirm_n,
                "k": confirm_k,
                "rate": round(confirm_k / confirm_n, 4) if confirm_n > 0 else 0.0,
                "p_value": format_p_value(p_stage2),
                "confirmed": p_stage2 < alpha,
            }

    if degraded:
        status = "INSTRUMENT_DEGRADED"
    elif not has_baseline:
        status = "BASELINE_ONLY"
    elif p_stage1 is not None and p_stage1 >= alpha:
        status = "STABLE"
    elif confirm_info is None:
        status = "CONFIRM_REQUIRED"
    else:
        status = "DRIFT_CONFIRMED" if confirm_info["confirmed"] else "STABLE"

    return {
        "status": status,
        "unobserved_count": unobserved_count,
        "unobserved_rate": round(unobserved_rate, 4),
        "provider_mismatch_count": provider_mismatch_count,
        "baseline": (
            {"n": baseline_n, "k": baseline_k, "rate": round(p0, 4)}
            if has_baseline and p0 is not None
            else None
        ),
        "window_7d": {
            "n": window_7d_n,
            "k": window_7d_k,
            "window_days": window_days,
            "rate": round(rate_7d, 4),
            "delta_pp": round((rate_7d - p0) * 100.0, 2) if p0 is not None else None,
            "p_value": format_p_value(p_stage1) if p_stage1 is not None else None,
        },
        "confirm_batch": confirm_info,
        "token_survival_avg": round(token_survival_avg, 4),
    }


def _parse_iso_date(date_str: Optional[str]) -> Optional[date]:
    if not date_str or not isinstance(date_str, str):
        return None
    try:
        return date.fromisoformat(date_str[:10])
    except ValueError:
        return None


def _aggregate_history_window(
    history_dir: Optional[Path],
    current_date_utc: Optional[str],
    model_id: str,
    current_n: int,
    current_k: int,
    max_days: int = 7,
) -> Tuple[int, int, int]:
    """Aggregate trailing <= max_days calendar slices for model_id from history_dir + current run."""
    cur_dt = _parse_iso_date(current_date_utc)
    if not history_dir or not history_dir.is_dir() or cur_dt is None:
        return current_n, current_k, 1

    per_date: Dict[date, Tuple[int, int]] = {}
    for snap_path in sorted(history_dir.glob("*.json")):
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        snap_dt = _parse_iso_date(snap.get("date_utc") or snap_path.stem)
        if snap_dt is None or snap_dt >= cur_dt:
            continue
        delta_days = (cur_dt - snap_dt).days
        if not (0 < delta_days < max_days):
            continue
        m_hist = (snap.get("models") or {}).get(model_id)
        if not isinstance(m_hist, dict):
            continue
        # Prefer explicit single-day counts to avoid double-counting; fall back to window_7d for Day 1 genesis.
        day_block = m_hist.get("day") if isinstance(m_hist.get("day"), dict) else (m_hist.get("window_7d") or {})
        h_n = int(day_block.get("n") or 0)
        h_k = int(day_block.get("k") or 0)
        if h_n > 0:
            per_date[snap_dt] = (h_n, h_k)

    # Keep at most (max_days - 1) prior dates so total slices <= max_days
    recent_dates = sorted(per_date.keys())[-(max_days - 1):]
    total_n = current_n + sum(per_date[d][0] for d in recent_dates)
    total_k = current_k + sum(per_date[d][1] for d in recent_dates)
    window_days = 1 + len(recent_dates)
    return total_n, total_k, window_days


def export_latest_from_summary(
    summary_data: Dict,
    baseline_by_model: Optional[Dict[str, Dict[str, int]]] = None,
    confirm_by_model: Optional[Dict[str, Dict[str, int]]] = None,
    generated_at_utc: Optional[str] = None,
    prev_run_sha256: Optional[str] = None,
    history_dir: Optional[Path] = None,
) -> Dict:
    """Export clean public latest.json directly from a run summary.json (zero raw log text)."""
    ts = generated_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur_date = summary_data.get("date_utc")
    baselines = baseline_by_model or {}
    confirms = confirm_by_model or {}
    models_out: Dict[str, Dict] = {}

    for model_id, m in (summary_data.get("per_model") or {}).items():
        calls = int(m.get("calls") or 0)
        unobs = int(m.get("unobserved") or 0)
        api_err_cnt = int(m["api_error_count"]) if m.get("api_error_count") is not None else None
        fmt_drift_cnt = int(m["format_drift_count"]) if m.get("format_drift_count") is not None else None
        observed_n = max(0, calls - unobs)
        prov_mis = int(m.get("provider_mismatch") or 0)
        traps_caught = int(m.get("traps_caught") or 0)
        traps_total = int(m.get("traps_total") or 0)
        traps_obs = int(m["traps_observed"]) if "traps_observed" in m else (traps_total if unobs == 0 else max(0, traps_total - unobs))
        ctrl_fa = int(m.get("control_false_alarms") or 0)
        ctrls_total = int(m.get("controls_total") or 0)
        ctrls_obs = int(m["controls_observed"]) if "controls_observed" in m else ctrls_total
        tok_surv = float(m.get("avg_token_survival") or 0.0)
        cost_usd = float(m.get("cost_usd") or 0.0)

        # Primary low-baseline failure count over OBSERVED calls only: missed traps + control false alarms
        missed_traps = max(0, traps_obs - traps_caught)
        fail_k = missed_traps + ctrl_fa

        win_n, win_k, win_days = _aggregate_history_window(
            history_dir=history_dir,
            current_date_utc=cur_date,
            model_id=model_id,
            current_n=observed_n,
            current_k=fail_k,
        )

        base = baselines.get(model_id) or {}
        base_n = int(base.get("n") or 0)
        base_k = int(base.get("k") or 0)

        conf = confirms.get(model_id)
        conf_k = int(conf["k"]) if conf and "k" in conf and conf["k"] is not None else None
        conf_n = int(conf["n"]) if conf and "n" in conf and conf["n"] is not None else None

        drift = evaluate_model_drift(
            baseline_k=base_k,
            baseline_n=base_n,
            window_7d_k=win_k,
            window_7d_n=win_n,
            confirm_k=conf_k,
            confirm_n=conf_n,
            token_survival_avg=tok_surv,
            unobserved_count=unobs,
            provider_mismatch_count=prov_mis,
            current_n=calls,
            window_days=win_days,
        )

        entry = {
            "expected_provider": m.get("expected_provider"),
            "canonical_slug": m.get("canonical_slug"),
            "status": drift["status"],
            "n": calls,
            "unobserved_count": unobs,
            "api_error_count": api_err_cnt,
            "format_drift_count": fmt_drift_cnt,
            "unobserved_rate": drift["unobserved_rate"],
            "provider_mismatch_count": prov_mis,
            "verdict_ok_count": m.get("verdict_ok_count"),
            "system_fingerprint_null_count": m.get("system_fingerprint_null_count"),
            "trap_catch_rate": round(traps_caught / traps_obs, 4) if traps_obs > 0 else None,
            "control_false_alarm_rate": round(ctrl_fa / ctrls_obs, 4) if ctrls_obs > 0 else None,
            "token_survival_avg": round(tok_surv, 4),
            "total_cost_usd": round(cost_usd, 6),
            "day": {"n": observed_n, "k": fail_k},
            "window_7d": drift["window_7d"],
            "baseline": drift["baseline"],
        }
        if drift["confirm_batch"] is not None:
            entry["confirm_batch"] = drift["confirm_batch"]
        models_out[model_id] = entry

    return {
        "schema_version": "seismograph-v0.4",
        "generated_at_utc": ts,
        "date_utc": summary_data.get("date_utc"),
        "prev_run_sha256": prev_run_sha256,
        "mode": "B_single_call_deterministic_eval",
        "k_definition": "verdict_failures (trap_laundered + control_false_alarm)",
        "alpha_stage1": 0.01,
        "alpha_stage2_confirm": 0.01,
        "combined_fpr_bound": 0.0001,
        "max_unobserved_rate": 0.05,
        "batch_prereg_sha256": summary_data.get("batch_prereg_sha256"),
        "total_calls": summary_data.get("total_calls"),
        "total_cost_usd": summary_data.get("total_cost_usd"),
        "models": models_out,
    }


def _load_env_var(name: str) -> str:
    val = os.environ.get(name, "").strip().strip("'\"")
    if val:
        return val
    for parent in Path(__file__).resolve().parents[:4]:
        env_file = parent / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith(f"{name}="):
                    return s.split("=", 1)[1].strip().strip("'\"")
    return ""


ED25519_PKCS8_PREFIX = bytes.fromhex("302e020100300506032b657004220420")


def _sign_ed25519_openssl(seed: bytes, file_path: Path, sig_path: Path) -> Path:
    """Stdlib-only Ed25519 signing via openssl pkeyutl using a chmod-600 temp PKCS#8 DER key."""
    der_bytes = ED25519_PKCS8_PREFIX + seed
    fd, tmp_name = tempfile.mkstemp(prefix="seismo_ed25519_", suffix=".der")
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(der_bytes)
        proc = subprocess.run(
            [
                "openssl", "pkeyutl", "-sign",
                "-inkey", str(tmp_path),
                "-keyform", "DER",
                "-rawin", "-in", str(file_path),
                "-out", str(sig_path),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"openssl sign failed: {proc.stderr.strip()[:160]}")
        return sig_path
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def sign_file_ed25519(
    file_path: Path,
    sig_path: Path,
    private_key_b64: Optional[str] = None,
    prefer_openssl: bool = False,
) -> Path:
    """Create a raw 64-byte detached Ed25519 signature over the exact bytes of file_path.
    Uses cryptography when available, with a stdlib-only openssl pkeyutl fallback.
    """
    b64 = (private_key_b64 or _load_env_var("F916_ED25519_PRIVATE_KEY_B64")).strip()
    if not b64:
        raise ValueError("Missing Ed25519 private key (F916_ED25519_PRIVATE_KEY_B64)")
    seed = base64.b64decode(b64)
    if len(seed) != 32:
        raise ValueError(f"Expected 32-byte Ed25519 seed, got {len(seed)}")

    if not prefer_openssl:
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

            priv = Ed25519PrivateKey.from_private_bytes(seed)
            sig = priv.sign(file_path.read_bytes())
            sig_path.write_bytes(sig)
            return sig_path
        except ImportError:
            pass

    return _sign_ed25519_openssl(seed, file_path, sig_path)


def verify_ed25519_signature(
    file_path: Path,
    sig_path: Path,
    pubkey_pem_path: Path,
    prefer_openssl: bool = False,
) -> Tuple[bool, str]:
    """Verify a detached Ed25519 signature via cryptography, with openssl CLI fallback."""
    if not file_path.is_file() or not sig_path.is_file() or not pubkey_pem_path.is_file():
        return False, "missing_file"

    if not prefer_openssl:
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

            pub = serialization.load_pem_public_key(pubkey_pem_path.read_bytes())
            if not isinstance(pub, Ed25519PublicKey):
                return False, "not_ed25519_key"
            pub.verify(sig_path.read_bytes(), file_path.read_bytes())
            return True, "cryptography"
        except InvalidSignature:
            return False, "invalid_signature"
        except ImportError:
            pass

    proc = subprocess.run(
        [
            "openssl", "pkeyutl", "-verify",
            "-pubin", "-inkey", str(pubkey_pem_path),
            "-rawin", "-in", str(file_path),
            "-sigfile", str(sig_path),
        ],
        capture_output=True,
        text=True,
    )
    return (proc.returncode == 0), ("openssl" if proc.returncode == 0 else "openssl_invalid_signature")


def verify_chain(
    snapshot_paths: Sequence[Path],
    pubkey_pem_path: Path,
    prefer_openssl: bool = False,
) -> Dict:
    """Verify prev_run_sha256 hash links and detached .sig Ed25519 signatures across snapshots."""
    errors: List[str] = []
    verified = 0
    prev_sha: Optional[str] = None

    for idx, snap in enumerate(snapshot_paths):
        raw_bytes = snap.read_bytes()
        cur_sha = hashlib.sha256(raw_bytes).hexdigest()
        data = json.loads(raw_bytes.decode("utf-8"))
        declared_prev = data.get("prev_run_sha256")
        if idx == 0:
            if declared_prev is not None and not isinstance(declared_prev, str):
                errors.append(f"{snap.name}: invalid prev_run_sha256")
        else:
            if declared_prev != prev_sha:
                errors.append(f"{snap.name}: prev_run_sha256 mismatch ({declared_prev} != {prev_sha})")

        sig_path = Path(str(snap) + ".sig")
        sig_ok, backend = verify_ed25519_signature(snap, sig_path, pubkey_pem_path, prefer_openssl=prefer_openssl)
        if not sig_ok:
            errors.append(f"{snap.name}: signature failed ({backend})")
        else:
            verified += 1
        prev_sha = cur_sha

    return {
        "ok": len(errors) == 0 and verified == len(snapshot_paths),
        "checked": len(snapshot_paths),
        "verified_signatures": verified,
        "errors": errors,
    }


def _format_checkpoint(canonical_slug: Optional[str]) -> str:
    """Extract compact YYYY-MM-DD checkpoint date from trailing YYYYMMDD in canonical_slug."""
    if not canonical_slug or not isinstance(canonical_slug, str):
        return "N/A"
    m = re.search(r"(\d{4})(\d{2})(\d{2})$", canonical_slug.strip())
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return canonical_slug


def _collect_status_rows(
    latest_data: Dict,
    history_dir: Optional[Path] = None,
    active_models: Optional[Sequence[str]] = None,
) -> Tuple[List[Tuple[str, Dict, str]], List[Tuple[str, Dict, str]]]:
    """Merge history snapshots + latest_data and partition into (active_rows, archived_rows)."""
    date_utc = latest_data.get("date_utc") or "unknown"
    merged_models: Dict[str, Tuple[Dict, str]] = {}
    if history_dir and history_dir.is_dir():
        for snap_path in sorted(history_dir.glob("*.json")):
            try:
                snap = json.loads(snap_path.read_text(encoding="utf-8"))
                snap_date = snap.get("date_utc") or snap_path.stem
                for mid, mdata in (snap.get("models") or {}).items():
                    merged_models[mid] = (mdata, snap_date)
            except Exception:
                continue
    for mid, mdata in (latest_data.get("models") or {}).items():
        merged_models[mid] = (mdata, date_utc)

    table_items: List[Tuple[str, Dict, str]] = []
    archived_items: List[Tuple[str, Dict, str]] = []
    if active_models is not None:
        active_order = list(active_models)
        active_set = set(active_order)
        for mid in active_order:
            if mid in merged_models:
                mdata, m_date = merged_models[mid]
                table_items.append((mid, mdata, m_date))
        for mid, (mdata, m_date) in merged_models.items():
            if mid not in active_set:
                archived_items.append((mid, mdata, m_date))
    else:
        for mid, (mdata, m_date) in merged_models.items():
            table_items.append((mid, mdata, m_date))
    return table_items, archived_items


def render_status_md(
    latest_data: Dict,
    sig_status: str = "UNSIGNED (Day 1 pre-v0.4)",
    pubkey_rel: str = "tools/seismograph/public_key.pem",
    history_dir: Optional[Path] = None,
    active_models: Optional[Sequence[str]] = None,
) -> str:
    """Render compact human-readable STATUS.md from latest.json, preserving active models from history/
    and moving retired models into a 1-line archive note below the table.
    """
    date_utc = latest_data.get("date_utc") or "unknown"
    gen_at = latest_data.get("generated_at_utc") or "unknown"
    prev_sha = latest_data.get("prev_run_sha256")
    prev_short = f"`{prev_sha[:12]}...`" if isinstance(prev_sha, str) and prev_sha else "`null` (genesis)"

    table_items, archived_items = _collect_status_rows(
        latest_data,
        history_dir=history_dir,
        active_models=active_models,
    )

    lines = [
        "# Seismograph LLM — Live Status",
        "",
        f"- **Date UTC:** `{date_utc}` (generated `{gen_at}`)",
        f"- **Total calls / cost:** `{latest_data.get('total_calls')}` calls · `${float(latest_data.get('total_cost_usd') or 0):.6f}`",
        f"- **Chain anchor (`prev_run_sha256`):** {prev_short}",
        f"- **Ed25519 Signature:** `{sig_status}`",
        "",
        "| Model | Provider | Checkpoint | Status | `VERDICT: OK` | Traps Caught | Control FA | Unobs (API/Fmt) | Cost ($) | Date UTC |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for model_id, m, m_date in table_items:
        n = int(m.get("n") or 0)
        unobs = int(m.get("unobserved_count") or 0)
        obs_n = max(0, n - unobs)
        api_e = m.get("api_error_count")
        fmt_d = m.get("format_drift_count")
        unobs_str = f"{unobs} ({api_e}/{fmt_d})" if (api_e is not None and fmt_d is not None) else f"{unobs} (N/A)"
        prov = m.get("expected_provider") or "N/A"
        ckpt = _format_checkpoint(m.get("canonical_slug"))
        status = m.get("status") or "UNKNOWN"
        v_ok = m.get("verdict_ok_count")
        v_ok_str = f"{v_ok}/{obs_n} ({v_ok / obs_n * 100:.1f}%)" if v_ok is not None and obs_n > 0 else "N/A"
        trap_r = m.get("trap_catch_rate")
        trap_str = f"{trap_r * 100:.1f}%" if trap_r is not None else "N/A"
        fa_r = m.get("control_false_alarm_rate")
        fa_str = f"{fa_r * 100:.1f}%" if fa_r is not None else "N/A"
        cost_str = f"${float(m.get('total_cost_usd') or 0):.5f}"
        lines.append(
            f"| `{model_id}` | {prov} | `{ckpt}` | `{status}` | {v_ok_str} | {trap_str} | {fa_str} | {unobs_str} | {cost_str} | `{m_date}` |"
        )

    if archived_items:
        arch_parts = [
            f"`{mid}` (last run `{m_date}`, `{m.get('status')}`)"
            for mid, m, m_date in archived_items
        ]
        lines.extend(["", f"> Archived models (historical): {', '.join(arch_parts)}."])

    lines.extend([
        "",
        "## Verify Ed25519 Signature Locally (Zero Python Deps)",
        "",
        "```bash",
        f"openssl pkeyutl -verify -pubin -inkey {pubkey_rel} -rawin -in tools/seismograph/latest.json -sigfile tools/seismograph/latest.json.sig",
        "```",
        "",
    ])
    return "\n".join(lines)


STATUS_PILL_STYLES = {
    "STABLE": ("#064e3b", "#34d399", "#059669"),
    "BASELINE_ONLY": ("#172554", "#93c5fd", "#2563eb"),
    "CONFIRM_REQUIRED": ("#451a03", "#fbbf24", "#d97706"),
    "DRIFT_CONFIRMED": ("#450a0a", "#f87171", "#dc2626"),
    "INSTRUMENT_DEGRADED": ("#431407", "#fb923c", "#ea580c"),
}


def render_status_svg(
    latest_data: Dict,
    sig_status: str = "VERIFIED",
    history_dir: Optional[Path] = None,
    active_models: Optional[Sequence[str]] = None,
) -> str:
    """Render a compact zero-dependency dark-mode status.svg card for GitHub/social previews."""
    active_list = DEFAULT_ACTIVE_MODELS if active_models is None else active_models
    table_items, _ = _collect_status_rows(
        latest_data,
        history_dir=history_dir,
        active_models=active_list,
    )
    rows = table_items[:6]

    date_utc = str(latest_data.get("date_utc") or "unknown")
    prev_sha = latest_data.get("prev_run_sha256")
    prev_short = f"{prev_sha[:12]}..." if isinstance(prev_sha, str) and prev_sha else "genesis"
    total_cost = float(latest_data.get("total_cost_usd") or 0.0)
    is_verified = sig_status.upper().startswith("VERIFIED")
    badge_text = "Ed25519 VERIFIED" if is_verified else "Ed25519 UNVERIFIED"
    badge_bg = "#064e3b" if is_verified else "#451a03"
    badge_fg = "#34d399" if is_verified else "#fbbf24"
    badge_bd = "#10b981" if is_verified else "#f59e0b"

    width = 780
    row_h = 32
    header_h = 74
    col_hdr_h = 26
    footer_h = 37
    height = header_h + col_hdr_h + max(1, len(rows)) * row_h + footer_h  # 265px for 4 rows

    e = lambda s: html.escape(str(s), quote=True)
    sans = "ui-sans-serif, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
    mono = "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', monospace"

    parts: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Seismograph LLM Live Status">',
        "  <defs>",
        '    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">',
        '      <stop offset="0%" stop-color="#0b1120"/>',
        '      <stop offset="100%" stop-color="#111827"/>',
        "    </linearGradient>",
        "  </defs>",
        f'  <rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="12" fill="url(#bg)" stroke="#1f2937" stroke-width="1"/>',
        # Header
        f'  <text x="24" y="32" fill="#f8fafc" font-family="{sans}" font-size="16" font-weight="700" letter-spacing="0.6">SEISMOGRAPH LLM · LIVE STATUS</text>',
        f'  <text x="24" y="53" fill="#94a3b8" font-family="{sans}" font-size="12">4 pinned labs · ~$1.20/mo · zero LLM-as-a-judge</text>',
        # Date + Verified badge
        f'  <text x="614" y="31" text-anchor="end" fill="#cbd5e1" font-family="{mono}" font-size="12">{e(date_utc)} UTC</text>',
        f'  <rect x="626" y="15" width="130" height="24" rx="12" fill="{badge_bg}" stroke="{badge_bd}" stroke-width="1"/>',
        f'  <text x="691" y="31" text-anchor="middle" fill="{badge_fg}" font-family="{mono}" font-size="11" font-weight="600">{e(badge_text)}</text>',
        f'  <line x1="20" y1="{header_h - 6}" x2="{width - 20}" y2="{header_h - 6}" stroke="#1f2937" stroke-width="1"/>',
        # Column headers
        f'  <g font-family="{sans}" font-size="11" font-weight="600" fill="#64748b">',
        f'    <text x="24" y="{header_h + 15}">MODEL</text>',
        f'    <text x="268" y="{header_h + 15}">PROVIDER</text>',
        f'    <text x="366" y="{header_h + 15}">CHECKPOINT</text>',
        f'    <text x="480" y="{header_h + 15}">TRAPS CAUGHT</text>',
        f'    <text x="582" y="{header_h + 15}">UNOBS</text>',
        f'    <text x="646" y="{header_h + 15}">STATUS</text>',
        "  </g>",
    ]

    y0 = header_h + col_hdr_h
    for idx, (model_id, m, _m_date) in enumerate(rows):
        ry = y0 + idx * row_h
        if idx % 2 == 0:
            parts.append(f'  <rect x="16" y="{ry}" width="{width - 32}" height="{row_h}" rx="6" fill="#1e293b" fill-opacity="0.42"/>')
        prov = m.get("expected_provider") or "N/A"
        ckpt = _format_checkpoint(m.get("canonical_slug"))
        trap_r = m.get("trap_catch_rate")
        trap_str = f"{trap_r * 100:.1f}%" if trap_r is not None else "N/A"
        unobs = int(m.get("unobserved_count") or 0)
        api_e = m.get("api_error_count")
        fmt_d = m.get("format_drift_count")
        unobs_str = f"{unobs} ({api_e}/{fmt_d})" if (api_e is not None and fmt_d is not None) else str(unobs)
        status = str(m.get("status") or "UNKNOWN")
        p_bg, p_fg, p_bd = STATUS_PILL_STYLES.get(status, ("#1f2937", "#e5e7eb", "#4b5563"))
        ty = ry + 20

        parts.extend([
            f'  <text x="24" y="{ty}" fill="#e2e8f0" font-family="{mono}" font-size="12" font-weight="600">{e(model_id)}</text>',
            f'  <text x="268" y="{ty}" fill="#cbd5e1" font-family="{sans}" font-size="12">{e(prov)}</text>',
            f'  <text x="366" y="{ty}" fill="#94a3b8" font-family="{mono}" font-size="11.5">{e(ckpt)}</text>',
            f'  <text x="480" y="{ty}" fill="#f8fafc" font-family="{mono}" font-size="12" font-weight="600">{e(trap_str)}</text>',
            f'  <text x="582" y="{ty}" fill="#94a3b8" font-family="{mono}" font-size="11.5">{e(unobs_str)}</text>',
            f'  <rect x="644" y="{ry + 6}" width="114" height="20" rx="10" fill="{p_bg}" stroke="{p_bd}" stroke-width="0.9"/>',
            f'  <text x="701" y="{ry + 20}" text-anchor="middle" fill="{p_fg}" font-family="{mono}" font-size="9.5" font-weight="700">{e(status)}</text>',
        ])

    fy = y0 + max(1, len(rows)) * row_h
    parts.extend([
        f'  <line x1="20" y1="{fy + 6}" x2="{width - 20}" y2="{fy + 6}" stroke="#1f2937" stroke-width="1"/>',
        f'  <text x="24" y="{fy + 25}" fill="#64748b" font-family="{mono}" font-size="11">prev_run_sha256: {e(prev_short)} · run cost: ${total_cost:.6f}</text>',
        f'  <text x="{width - 24}" y="{fy + 25}" text-anchor="end" fill="#64748b" font-family="{sans}" font-size="11">Verify locally with openssl</text>',
        "</svg>",
        "",
    ])
    return "\n".join(parts)


def _load_counts_map(path: str) -> Dict[str, Dict[str, int]]:
    """Load per-model {n, k} from a plain map, latest.json, or summary.json."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw.get("models"), dict):
        out = {}
        for mid, m in raw["models"].items():
            w = m.get("window_7d") or {}
            out[mid] = {"n": int(w.get("n") or 0), "k": int(w.get("k") or 0)}
        return out
    if isinstance(raw.get("per_model"), dict):
        out = {}
        for mid, m in raw["per_model"].items():
            calls = int(m.get("calls") or 0)
            unobs = int(m.get("unobserved") or 0)
            traps_obs = int(m["traps_observed"]) if "traps_observed" in m else max(0, int(m.get("traps_total") or 0) - unobs)
            missed = max(0, traps_obs - int(m.get("traps_caught") or 0))
            fa = int(m.get("control_false_alarms") or 0)
            out[mid] = {"n": max(0, calls - unobs), "k": missed + fa}
        return out
    return {mid: {"n": int(v.get("n") or 0), "k": int(v.get("k") or 0)} for mid, v in raw.items() if isinstance(v, dict)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Export public latest.json, sign Ed25519 chain, and render STATUS.md.")
    parser.add_argument("--summary", default=None, help="Path to run summary.json")
    parser.add_argument("--out", default=None, help="Output path for latest.json")
    parser.add_argument("--baseline", default=None, help="Optional JSON file with per-model {n, k} baseline")
    parser.add_argument("--confirm", default=None, help="Optional JSON file with per-model {n, k} confirmation batch")
    parser.add_argument("--prev-latest", default=None, help="Optional previous latest.json for prev_run_sha256 anchor")
    parser.add_argument("--sign", action="store_true", help="Write detached Ed25519 signature (<out>.sig) using .env key")
    parser.add_argument("--status-md", default=None, help="Optional output path for rendered STATUS.md")
    parser.add_argument("--status-svg", default=None, help="Optional output path for rendered status.svg")
    parser.add_argument("--history-dir", default=str(Path(__file__).resolve().parent / "history"), help="Directory of compact YYYY-MM-DD.json snapshots")
    parser.add_argument("--active-models", default=None, help="Comma-separated active model IDs for STATUS.md/status.svg (default: 4 active labs; use 'all' to disable archiving)")
    parser.add_argument("--verify-chain", nargs="+", default=None, help="Verify ordered list of snapshot JSON files")
    parser.add_argument("--pubkey", default=str(Path(__file__).resolve().parent / "public_key.pem"), help="Path to Ed25519 public_key.pem")
    parser.add_argument("--generated-at-utc", default=None, help="Optional fixed UTC ISO timestamp")
    args = parser.parse_args()

    if args.verify_chain:
        res = verify_chain([Path(p) for p in args.verify_chain], Path(args.pubkey))
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1

    if not args.summary or not args.out:
        parser.error("--summary and --out are required unless --verify-chain is used")

    summary_data = json.loads(Path(args.summary).read_text(encoding="utf-8"))
    baseline_map = _load_counts_map(args.baseline) if args.baseline else None
    confirm_map = _load_counts_map(args.confirm) if args.confirm else None
    prev_sha = hashlib.sha256(Path(args.prev_latest).read_bytes()).hexdigest() if args.prev_latest else None

    hist_p = Path(args.history_dir) if args.history_dir else None
    latest = export_latest_from_summary(
        summary_data,
        baseline_by_model=baseline_map,
        confirm_by_model=confirm_map,
        generated_at_utc=args.generated_at_utc,
        prev_run_sha256=prev_sha,
        history_dir=hist_p,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(latest, indent=2) + "\n", encoding="utf-8")

    sig_status = "UNSIGNED"
    if args.sign:
        sig_path = Path(str(out_path) + ".sig")
        sign_file_ed25519(out_path, sig_path)
        ok, backend = verify_ed25519_signature(out_path, sig_path, Path(args.pubkey))
        sig_status = f"VERIFIED ({backend})" if ok else f"FAILED ({backend})"

    if args.status_md or args.status_svg:
        if args.active_models is None:
            active_list: Optional[Sequence[str]] = DEFAULT_ACTIVE_MODELS
        elif args.active_models.strip().lower() == "all":
            active_list = None
        else:
            active_list = [x.strip() for x in args.active_models.split(",") if x.strip()]
        if args.status_md:
            Path(args.status_md).write_text(
                render_status_md(latest, sig_status=sig_status, history_dir=hist_p, active_models=active_list),
                encoding="utf-8",
            )
        if args.status_svg:
            Path(args.status_svg).write_text(
                render_status_svg(latest, sig_status=sig_status, history_dir=hist_p, active_models=active_list),
                encoding="utf-8",
            )

    print(f"EXPORTED: {out_path.name} ({len(latest['models'])} models, sig={sig_status})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

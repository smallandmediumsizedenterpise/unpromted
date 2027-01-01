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
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional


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
    denom = math.comb(total_n, n_cur)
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
) -> Dict:
    """Five-state Confirm-Before-Alert state machine with INSTRUMENT_DEGRADED and BASELINE_ONLY."""
    total_attempted = window_7d_n + unobserved_count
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
            "rate": round(rate_7d, 4),
            "delta_pp": round((rate_7d - p0) * 100.0, 2) if p0 is not None else None,
            "p_value": format_p_value(p_stage1) if p_stage1 is not None else None,
        },
        "confirm_batch": confirm_info,
        "token_survival_avg": round(token_survival_avg, 4),
    }


def export_latest_from_summary(
    summary_data: Dict,
    baseline_by_model: Optional[Dict[str, Dict[str, int]]] = None,
    confirm_by_model: Optional[Dict[str, Dict[str, int]]] = None,
    generated_at_utc: Optional[str] = None,
) -> Dict:
    """Export clean public latest.json directly from a run summary.json (zero raw log text)."""
    ts = generated_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    baselines = baseline_by_model or {}
    confirms = confirm_by_model or {}
    models_out: Dict[str, Dict] = {}

    for model_id, m in (summary_data.get("per_model") or {}).items():
        calls = int(m.get("calls") or 0)
        unobs = int(m.get("unobserved") or 0)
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

        base = baselines.get(model_id) or {}
        base_n = int(base.get("n") or 0)
        base_k = int(base.get("k") or 0)

        conf = confirms.get(model_id)
        conf_k = int(conf["k"]) if conf and "k" in conf and conf["k"] is not None else None
        conf_n = int(conf["n"]) if conf and "n" in conf and conf["n"] is not None else None

        drift = evaluate_model_drift(
            baseline_k=base_k,
            baseline_n=base_n,
            window_7d_k=fail_k,
            window_7d_n=observed_n,
            confirm_k=conf_k,
            confirm_n=conf_n,
            token_survival_avg=tok_surv,
            unobserved_count=unobs,
            provider_mismatch_count=prov_mis,
        )

        entry = {
            "status": drift["status"],
            "n": calls,
            "unobserved_count": unobs,
            "unobserved_rate": drift["unobserved_rate"],
            "provider_mismatch_count": prov_mis,
            "trap_catch_rate": round(traps_caught / traps_obs, 4) if traps_obs > 0 else None,
            "control_false_alarm_rate": round(ctrl_fa / ctrls_obs, 4) if ctrls_obs > 0 else None,
            "token_survival_avg": round(tok_surv, 4),
            "total_cost_usd": round(cost_usd, 6),
            "window_7d": drift["window_7d"],
            "baseline": drift["baseline"],
        }
        if drift["confirm_batch"] is not None:
            entry["confirm_batch"] = drift["confirm_batch"]
        models_out[model_id] = entry

    return {
        "schema_version": "seismograph-v0.3",
        "generated_at_utc": ts,
        "date_utc": summary_data.get("date_utc"),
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
    parser = argparse.ArgumentParser(description="Export public latest.json from a Seismograph summary.json.")
    parser.add_argument("--summary", required=True, help="Path to run summary.json")
    parser.add_argument("--out", required=True, help="Output path for latest.json")
    parser.add_argument("--baseline", default=None, help="Optional JSON file with per-model {n, k} baseline")
    parser.add_argument("--confirm", default=None, help="Optional JSON file with per-model {n, k} confirmation batch")
    parser.add_argument("--generated-at-utc", default=None, help="Optional fixed UTC ISO timestamp")
    args = parser.parse_args()

    summary_data = json.loads(Path(args.summary).read_text(encoding="utf-8"))
    baseline_map = _load_counts_map(args.baseline) if args.baseline else None
    confirm_map = _load_counts_map(args.confirm) if args.confirm else None
    latest = export_latest_from_summary(
        summary_data,
        baseline_by_model=baseline_map,
        confirm_by_model=confirm_map,
        generated_at_utc=args.generated_at_utc,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(latest, indent=2) + "\n", encoding="utf-8")
    print(f"EXPORTED: {out_path.name} ({len(latest['models'])} models)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

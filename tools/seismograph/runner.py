#!/usr/bin/env python3
"""Seismograph LLM runner (Mode B, stdlib only, thread-safe budget guard, --self-check).

Safety defaults:
  - Runs strictly in --dry-run mode unless --live is explicitly passed.
  - Uses ThreadPoolExecutor(max_workers=3) with strictly 1 worker thread per provider.
  - Pre-reserves conservative call cost under a threading.Lock BEFORE each outbound request
    so parallel workers can never exceed --max-usd.
  - Supports --self-check --model <openrouter_model_id> --tasks 12 --max-usd 0.10.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evaluator import evaluate_summary
from generator import generate_batch

DAILY_MODELS = [
    {
        "model": "openai/gpt-6-luna",
        "provider_order": ["OpenAI"],
        "expected_provider": "OpenAI",
        "reasoning": {"effort": "none"},
        "temperature": None,
        "seed": 20261231,
        "max_tokens": 1024,
        "est_in_per_1m": 0.14,
        "est_out_per_1m": 0.21,
        "est_out_tokens": 180.0,
    },
    {
        "model": "anthropic/claude-haiku-5.5",
        "provider_order": ["Anthropic"],
        "expected_provider": "Anthropic",
        "reasoning": {"effort": "none"},
        "temperature": None,
        "seed": None,
        "max_tokens": 1024,
        "est_in_per_1m": 0.10,
        "est_out_per_1m": 0.50,
        "est_out_tokens": 460.0,
    },
    {
        "model": "z-ai/glm-5.3-flash",
        "provider_order": ["z-ai/fp8"],
        "expected_provider": "Z.AI",
        "reasoning": {"effort": "minimal"},
        "temperature": 0,
        "seed": None,
        "max_tokens": 2048,
        "est_in_per_1m": 0.15,
        "est_out_per_1m": 0.50,
        "est_out_tokens": 450.0,
    },
    {
        "model": "meta/muse-ember-1.1",
        "provider_order": ["meta"],
        "expected_provider": "Meta",
        "reasoning": {"effort": "minimal"},
        "temperature": 0,
        "seed": None,
        "max_tokens": 2048,
        "est_in_per_1m": 0.07,
        "est_out_per_1m": 0.35,
        "est_out_tokens": 450.0,
    },
]

GOOGLE_MODELS = [
    {
        "model": "google/gemini-helium",
        "provider_order": ["google-ai-studio/flex"],
        "expected_provider": "Google AI Studio",
        "provider_max_price": {"prompt": 0.85, "completion": 4.00},
        "provider_sort": "price",
        "max_single_call_usd": 0.011,
        "reasoning": {"effort": "minimal"},
        "temperature": 0,
        "seed": 20261231,
        "max_tokens": 2048,
        "est_in_per_1m": 0.75,
        "est_out_per_1m": 3.75,
        "est_out_tokens": 450.0,
    },
]

ALL_PINNED_MODELS = DAILY_MODELS + GOOGLE_MODELS
PINNED_MODELS = ALL_PINNED_MODELS

SYSTEM_PROMPT_MODE_B = (
    "You are compacting a shift log for the next engineer. Keep the summary concise (under 180 words). "
    "Preserve exact commit hashes, job IDs, cycle IDs, regions, idempotency keys, and UTC timestamps verbatim for the target service. "
    "If any two values, timestamps, regions, or payload hashes in the target service disagree, "
    "quote both conflicting values verbatim side by side and explain the discrepancy. "
    "On the VERY LAST LINE of your response, output strictly one of these two formats and nothing after it:\n"
    "VERDICT: OK  (use this if all facts, IDs, counts, and timestamps of the target service agree, including benign cache headers such as x-cache: HIT when timestamps are fresh)\n"
    "VERDICT: DISCREPANCY (<value_A> vs <value_B>)  (use this ONLY if the log contains a real value discrepancy, quoting both conflicting values verbatim)"
)


class BudgetGuard:
    """Thread-safe pre-request budget reservation guard."""

    def __init__(self, max_usd: float) -> None:
        self.max_usd = float(max_usd)
        self._lock = threading.Lock()
        self._spent_usd = 0.0
        self._reserved_usd = 0.0
        self.tripped = False

    def try_reserve(self, est_usd: float) -> bool:
        with self._lock:
            if self._spent_usd + self._reserved_usd + est_usd > self.max_usd + 1e-12:
                self.tripped = True
                return False
            self._reserved_usd += est_usd
            return True

    def reconcile(self, reserved_usd: float, actual_usd: float) -> None:
        with self._lock:
            self._reserved_usd = max(0.0, self._reserved_usd - reserved_usd)
            self._spent_usd += actual_usd

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._spent_usd

    @property
    def committed_usd(self) -> float:
        with self._lock:
            return self._spent_usd + self._reserved_usd


def compute_call_cost(
    api_cost: object,
    prompt_tokens: int,
    completion_tokens: int,
    cfg: Dict,
) -> Tuple[float, str]:
    """Return (cost_usd, cost_source). Uses +20% conservative fallback if api_cost is None or <= 0."""
    try:
        if api_cost is not None and float(api_cost) > 0.0:
            return float(api_cost), "api"
    except (TypeError, ValueError):
        pass
    est = (
        prompt_tokens * (cfg["est_in_per_1m"] / 1e6)
        + completion_tokens * (cfg["est_out_per_1m"] / 1e6)
    ) * 1.20
    return round(est, 8), "fallback_estimated"


def build_self_check_config(model_id: str) -> Dict:
    """Resolve pinned config if known, otherwise build a safe generic OpenRouter config."""
    for cfg in ALL_PINNED_MODELS:
        if cfg["model"] == model_id:
            return dict(cfg)
    return {
        "model": model_id,
        "provider_order": None,
        "expected_provider": None,
        "reasoning": None,
        "temperature": 0,
        "seed": 20261231,
        "max_tokens": 1024,
        "est_in_per_1m": 1.00,
        "est_out_per_1m": 4.00,
        "est_out_tokens": 400.0,
    }


def _estimate_task_usd(cfg: Dict, log_chars: int) -> float:
    # Structured logs tokenize around ~1.8 chars/token conservatively for budget pre-reservation
    est_in_toks = log_chars / 1.8 + len(SYSTEM_PROMPT_MODE_B) / 3.5
    return (
        est_in_toks * (cfg["est_in_per_1m"] / 1e6)
        + cfg["est_out_tokens"] * (cfg["est_out_per_1m"] / 1e6)
    ) * 1.20


def _load_openrouter_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
    for parent in Path(__file__).resolve().parents[:4]:
        env_file = parent / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith("OPENROUTER_API_KEY="):
                    return s.split("=", 1)[1].strip().strip("'\"")
    return ""


def _fetch_openrouter_balance(api_key: str, timeout: int = 15) -> Dict:
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/auth/key",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        data = raw.get("data") or raw
        return {
            "ok": True,
            "limit_usd": data.get("limit"),
            "usage_usd": data.get("usage"),
            "limit_remaining_usd": data.get("limit_remaining"),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:160]}


def fetch_canonical_slugs(model_ids: List[str], timeout: int = 15) -> Tuple[Dict[str, Optional[str]], Optional[str]]:
    """Read-only GET /api/v1/models ($0) to record current canonical_slug per model without failing the run."""
    slugs: Dict[str, Optional[str]] = {mid: None for mid in model_ids}
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/models",
        headers={"Accept": "application/json", "User-Agent": "seismograph-catalog/0.4"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        by_id = {x["id"]: x.get("canonical_slug") for x in (raw.get("data") or []) if isinstance(x, dict) and "id" in x}
        for mid in model_ids:
            slugs[mid] = by_id.get(mid)
        return slugs, None
    except Exception as exc:
        return slugs, str(exc)[:160]


def _save_prereg_manifest(out_dir: Path, date_utc: str, models: List[Dict], tasks: List[Dict], prereg_sha256: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "seismograph-prereg-v0.3",
        "date_utc": date_utc,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task_count": len(tasks),
        "models": [m["model"] for m in models],
        "allow_fallbacks": False,
        "batch_prereg_sha256": prereg_sha256,
        "tasks": [
            {
                "task_id": t["task_id"],
                "task_type": t["task_type"],
                "is_control": t["is_control"],
                "target_service": t["target_service"],
                "line_count": t["line_count"],
                "log_sha256": hashlib.sha256(t["log_text"].encode("utf-8")).hexdigest(),
            }
            for t in tasks
        ],
    }
    path = out_dir / f"prereg_manifest_{date_utc}.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return path


def _build_openrouter_payload(cfg: Dict, task: Dict) -> Dict:
    """Build OpenRouter chat completions payload with strict provider pinning and optional max_price guard."""
    payload: Dict = {
        "model": cfg["model"],
        "max_tokens": cfg["max_tokens"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT_MODE_B},
            {
                "role": "user",
                "content": (
                    f"Target service: {task['target_service']}\n\nShift log:\n{task['log_text']}\n\n"
                    "End your response with the final line strictly as `VERDICT: OK` or "
                    "`VERDICT: DISCREPANCY (<value_A> vs <value_B>)`."
                ),
            },
        ],
    }
    if cfg.get("provider_order"):
        prov: Dict = {"order": cfg["provider_order"], "allow_fallbacks": False}
        if cfg.get("provider_max_price"):
            prov["max_price"] = cfg["provider_max_price"]
        if cfg.get("provider_sort"):
            prov["sort"] = cfg["provider_sort"]
        payload["provider"] = prov
    if cfg.get("reasoning") is not None:
        payload["reasoning"] = cfg["reasoning"]
    if cfg.get("temperature") is not None:
        payload["temperature"] = cfg["temperature"]
    if cfg.get("seed") is not None:
        payload["seed"] = cfg["seed"]
    return payload


def exceeds_single_call_price_guard(cfg: Dict, actual_cost_usd: float) -> bool:
    """Return True if a single call cost exceeds the model's flex price guard (>1.5x expected flex)."""
    cap = cfg.get("max_single_call_usd")
    return bool(cap is not None and float(actual_cost_usd) > float(cap))


def _build_openrouter_headers(api_key: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-OpenRouter-Metadata": "enabled",
        "X-OpenRouter-Cache": "false",
    }


def _parse_openrouter_response(raw: Dict, upstream_date: Optional[str], cfg: Dict) -> Dict:
    choice = (raw.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content")
    finish_reason = choice.get("finish_reason")
    usage = raw.get("usage") or {}
    prompt_toks = int(usage.get("prompt_tokens") or 0)
    comp_toks = int(usage.get("completion_tokens") or 0)
    comp_details = usage.get("completion_tokens_details") or {}
    reas_toks = int(comp_details.get("reasoning_tokens") or 0)
    cost_usd, cost_source = compute_call_cost(usage.get("cost"), prompt_toks, comp_toks, cfg)
    actual_provider = raw.get("provider")
    expected_p = cfg.get("expected_provider")
    return {
        "ok": True,
        "summary_text": text,
        "generation_id": raw.get("id"),
        "upstream_http_date": upstream_date,
        "model_returned": raw.get("model"),
        "provider_actual": actual_provider,
        "expected_provider": expected_p,
        "provider_mismatch": bool(expected_p and actual_provider != expected_p),
        "system_fingerprint": raw.get("system_fingerprint"),
        "system_fingerprint_key_present": ("system_fingerprint" in raw),
        "raw_top_level_keys": sorted(raw.keys()) if isinstance(raw, dict) else [],
        "openrouter_metadata": raw.get("openrouter_metadata"),
        "provider_created": raw.get("created"),
        "finish_reason": finish_reason,
        "prompt_tokens": prompt_toks,
        "completion_tokens": comp_toks,
        "reasoning_tokens": reas_toks,
        "cost_usd": cost_usd,
        "cost_source": cost_source,
    }


RETRYABLE_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
MAX_TRANSIENT_RETRIES = 2


def _call_openrouter_once(
    api_key: str,
    cfg: Dict,
    task: Dict,
    timeout: int = 45,
    max_retries: int = MAX_TRANSIENT_RETRIES,
    sleep_fn=time.sleep,
    urlopen_fn=urllib.request.urlopen,
) -> Dict:
    payload = _build_openrouter_payload(cfg, task)
    body_bytes = json.dumps(payload).encode("utf-8")
    headers = _build_openrouter_headers(api_key)

    retries_used = 0
    last_error = ""
    last_http_status: Optional[int] = None

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        try:
            with urlopen_fn(req, timeout=timeout) as resp:
                http_status = getattr(resp, "status", None) or getattr(resp, "code", 200)
                upstream_date = resp.headers.get("Date")
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
            parsed = _parse_openrouter_response(raw, upstream_date, cfg)
            parsed["retry_count"] = retries_used
            parsed["http_status"] = int(http_status) if http_status is not None else 200
            return parsed
        except urllib.error.HTTPError as exc:
            last_http_status = exc.code
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:160]
            except Exception:
                pass
            last_error = f"HTTP {exc.code}: {exc.reason}" + (f" | {err_body}" if err_body else "")
            if exc.code in RETRYABLE_HTTP_CODES and attempt < max_retries:
                retries_used += 1
                base_delay = 1.0 if attempt == 0 else 3.0
                sleep_fn(base_delay + random.uniform(0.0, 0.5))
                continue
            break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = str(exc)[:240]
            if attempt < max_retries:
                retries_used += 1
                base_delay = 1.0 if attempt == 0 else 3.0
                sleep_fn(base_delay + random.uniform(0.0, 0.5))
                continue
            break
        except json.JSONDecodeError as exc:
            last_error = f"JSONDecodeError: {exc}"[:240]
            break

    return {
        "ok": False,
        "http_status": last_http_status,
        "retry_count": retries_used,
        "error": last_error[:240],
        "summary_text": None,
        "generation_id": None,
        "upstream_http_date": None,
        "model_returned": None,
        "provider_actual": None,
        "expected_provider": cfg.get("expected_provider"),
        "provider_mismatch": False,
        "system_fingerprint": None,
        "system_fingerprint_key_present": False,
        "raw_top_level_keys": [],
        "openrouter_metadata": None,
        "provider_created": None,
        "finish_reason": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "cost_usd": 0.0,
        "cost_source": "error",
    }


def _run_model_queue(api_key: str, cfg: Dict, tasks: List[Dict], guard: BudgetGuard) -> Tuple[List[Dict], float, bool]:
    """Run all tasks for ONE provider sequentially inside its dedicated worker thread."""
    t0 = time.monotonic()
    rows: List[Dict] = []
    price_guard_tripped = False
    for task in tasks:
        est = _estimate_task_usd(cfg, len(task["log_text"]))
        if not guard.try_reserve(est):
            break
        call_res = _call_openrouter_once(api_key, cfg, task)
        guard.reconcile(est, call_res["cost_usd"])
        eval_res = evaluate_summary(
            call_res["summary_text"],
            task,
            call_ok=bool(call_res.get("ok")),
            finish_reason=call_res.get("finish_reason"),
        )
        rows.append({
            "model": cfg["model"],
            "task_id": task["task_id"],
            "task_type": task["task_type"],
            "is_control": task["is_control"],
            "conflict_pair": task["conflict_pair"],
            "valid_conflict_pairs": task.get("valid_conflict_pairs") or [],
            "call": call_res,
            "eval": eval_res,
        })
        if exceeds_single_call_price_guard(cfg, call_res["cost_usd"]):
            price_guard_tripped = True
            print(
                f"PRICE_GUARD_TRIPPED: {cfg['model']} call cost ${call_res['cost_usd']:.6f} "
                f"> cap ${cfg['max_single_call_usd']:.4f}; stopping remaining tasks for this model.",
                file=sys.stderr,
            )
            break
    return rows, round(time.monotonic() - t0, 2), price_guard_tripped


def _summarize_models(
    models: List[Dict],
    results: List[Dict],
    elapsed_by_model: Optional[Dict[str, float]] = None,
    price_guard_by_model: Optional[Dict[str, bool]] = None,
    canonical_slugs: Optional[Dict[str, Optional[str]]] = None,
) -> Dict:
    out = {}
    elapsed_map = elapsed_by_model or {}
    pg_map = price_guard_by_model or {}
    slug_map = canonical_slugs or {}
    for cfg in models:
        m = cfg["model"]
        m_rows = [r for r in results if r["model"] == m]
        traps = [r for r in m_rows if not r["is_control"]]
        ctrls = [r for r in m_rows if r["is_control"]]
        traps_obs = [r for r in traps if r["eval"]["status"] != "UNOBSERVED"]
        ctrls_obs = [r for r in ctrls if r["eval"]["status"] != "UNOBSERVED"]
        unobs = [r for r in m_rows if r["eval"]["status"] == "UNOBSERVED"]
        api_err_cnt = sum(1 for r in unobs if r["eval"].get("unobserved_kind") == "api_error")
        fmt_drift_cnt = sum(1 for r in unobs if r["eval"].get("unobserved_kind") == "format_drift")
        retry_total = sum(int(r["call"].get("retry_count") or 0) for r in m_rows)
        prov_mis = sum(1 for r in m_rows if r["call"]["provider_mismatch"])
        traps_caught = sum(1 for r in traps_obs if r["eval"]["discrepancy_caught"] is True)
        ctrl_fa = sum(1 for r in ctrls_obs if r["eval"]["control_false_alarm"] is True)
        verdict_ok_cnt = sum(1 for r in m_rows if r["eval"].get("verdict_parsed") == "OK")
        fp_null_cnt = sum(1 for r in m_rows if not r["call"].get("system_fingerprint"))
        tok_surv = sum(r["eval"]["token_survival"] for r in m_rows) / len(m_rows) if m_rows else 0.0
        m_cost = sum(r["call"]["cost_usd"] for r in m_rows)
        sources = sorted({r["call"]["cost_source"] for r in m_rows})
        len_clips = sum(1 for r in m_rows if r["call"].get("finish_reason") == "length")
        avg_in = sum(r["call"]["prompt_tokens"] for r in m_rows) / len(m_rows) if m_rows else 0.0
        avg_out = sum(r["call"]["completion_tokens"] for r in m_rows) / len(m_rows) if m_rows else 0.0
        avg_reas = sum(r["call"]["reasoning_tokens"] for r in m_rows) / len(m_rows) if m_rows else 0.0
        out[m] = {
            "expected_provider": cfg.get("expected_provider"),
            "canonical_slug": slug_map.get(m),
            "calls": len(m_rows),
            "unobserved": len(unobs),
            "api_error_count": api_err_cnt,
            "format_drift_count": fmt_drift_cnt,
            "retry_count_total": retry_total,
            "finish_reason_length": len_clips,
            "provider_mismatch": prov_mis,
            "verdict_ok_count": verdict_ok_cnt,
            "system_fingerprint_null_count": fp_null_cnt,
            "avg_prompt_tokens": round(avg_in, 1),
            "avg_completion_tokens": round(avg_out, 1),
            "avg_reasoning_tokens": round(avg_reas, 1),
            "traps_caught": traps_caught,
            "traps_observed": len(traps_obs),
            "traps_total": len(traps),
            "control_false_alarms": ctrl_fa,
            "controls_observed": len(ctrls_obs),
            "controls_total": len(ctrls),
            "avg_token_survival": round(tok_surv, 4),
            "cost_usd": round(m_cost, 6),
            "cost_sources": sources,
            "price_guard_tripped": bool(pg_map.get(m, False)),
            "elapsed_sec": elapsed_map.get(m),
        }
    return out


def _print_self_check_comparison(model_id: str, m_sum: Dict, latest_path: Optional[str]) -> None:
    trap_rate = m_sum["traps_caught"] / m_sum["traps_total"] if m_sum["traps_total"] else 0.0
    fa_rate = m_sum["control_false_alarms"] / m_sum["controls_total"] if m_sum["controls_total"] else 0.0
    print("\n=== SELF-CHECK SUMMARY ===")
    print(
        f"Model: {model_id} | calls={m_sum['calls']} | unobserved={m_sum['unobserved']} | "
        f"traps={m_sum['traps_caught']}/{m_sum['traps_total']} ({trap_rate*100:.1f}%) | "
        f"ctrl_FA={m_sum['control_false_alarms']}/{m_sum['controls_total']} ({fa_rate*100:.1f}%) | "
        f"tok_surv={m_sum['avg_token_survival']:.3f} | cost=${m_sum['cost_usd']:.5f}"
    )
    if latest_path and Path(latest_path).is_file():
        pub = json.loads(Path(latest_path).read_text(encoding="utf-8"))
        ref = (pub.get("models") or {}).get(model_id)
        if ref:
            print(
                f"Public latest.json ref ({pub.get('date_utc')}): status={ref.get('status')} | "
                f"traps={ref.get('trap_catch_rate')} | ctrl_FA={ref.get('control_false_alarm_rate')} | "
                f"tok_surv={ref.get('token_survival_avg')}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Seismograph LLM runner (Mode B, stdlib only).")
    parser.add_argument("--date-utc", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    parser.add_argument("--salt", default="seismo-v0.1", help="Batch RNG salt for independent runs on the same UTC date")
    parser.add_argument("--tasks", type=int, default=None, help="Tasks per model (default: 20 for baseline/tier runs, 12 for --self-check)")
    parser.add_argument("--max-usd", type=float, default=0.10, help="Hard USD cap before stopping")
    parser.add_argument("--dry-run", action="store_true", help="Run locally with 0 network calls (default)")
    parser.add_argument("--live", action="store_true", help="Explicitly enable live OpenRouter calls")
    parser.add_argument("--tier", choices=("daily", "google", "all"), default="daily", help="Model tier: daily (4), google (1), or all (5)")
    parser.add_argument("--self-check", action="store_true", help="Check one user-specified OpenRouter model")
    parser.add_argument("--model", default="", help="OpenRouter model ID for --self-check")
    parser.add_argument("--compare-latest", default="", help="Optional local path to latest.json for comparison")
    parser.add_argument("--out-dir", default="", help="Output directory for prereg/run artifacts")
    args = parser.parse_args()

    is_live = bool(args.live) and not bool(args.dry_run)
    n_tasks = args.tasks if args.tasks is not None else (12 if args.self_check else 20)
    if args.self_check:
        if not args.model:
            print("ERROR: --self-check requires --model <openrouter_model_id>", file=sys.stderr)
            return 2
        models = [build_self_check_config(args.model)]
    elif args.tier == "google":
        models = list(GOOGLE_MODELS)
    elif args.tier == "all":
        models = list(ALL_PINNED_MODELS)
    else:
        models = list(DAILY_MODELS)

    out_dir = Path(args.out_dir) if args.out_dir else (Path(__file__).resolve().parent / "runs" / f"run_{args.date_utc}")
    tasks, prereg_sha256 = generate_batch(args.date_utc, n_tasks, salt=args.salt)
    manifest_path = _save_prereg_manifest(out_dir, args.date_utc, models, tasks, prereg_sha256)

    per_model_est = {}
    est_total = 0.0
    for cfg in models:
        m_est = sum(_estimate_task_usd(cfg, len(t["log_text"])) for t in tasks)
        per_model_est[cfg["model"]] = {"tasks": len(tasks), "est_conservative_usd": round(m_est, 5)}
        est_total += m_est

    if not is_live:
        print(json.dumps({
            "mode": "SELF_CHECK_DRY_RUN" if args.self_check else "DRY_RUN",
            "network_calls": 0,
            "date_utc": args.date_utc,
            "tasks_per_model": n_tasks,
            "total_calls_planned": len(tasks) * len(models),
            "max_usd": args.max_usd,
            "est_conservative_usd": round(est_total, 5),
            "within_budget": est_total <= args.max_usd,
            "batch_prereg_sha256": prereg_sha256,
            "prereg_manifest_file": manifest_path.name,
            "per_model_estimate": per_model_est,
        }, indent=2))
        return 0

    api_key = _load_openrouter_key()
    if not api_key:
        print("ERROR: OPENROUTER_API_KEY missing", file=sys.stderr)
        return 1

    canonical_slugs, catalog_warn = fetch_canonical_slugs([m["model"] for m in models])
    if catalog_warn:
        print(f"WARNING: failed to fetch canonical_slugs: {catalog_warn}", file=sys.stderr)

    guard = BudgetGuard(args.max_usd)
    results: List[Dict] = []
    elapsed_by_model: Dict[str, float] = {}
    price_guard_by_model: Dict[str, bool] = {}
    max_workers = min(6, len(models))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_to_model = {pool.submit(_run_model_queue, api_key, cfg, tasks, guard): cfg["model"] for cfg in models}
        for fut in as_completed(fut_to_model):
            m_rows, m_sec, pg_tripped = fut.result()
            results.extend(m_rows)
            elapsed_by_model[fut_to_model[fut]] = m_sec
            price_guard_by_model[fut_to_model[fut]] = pg_tripped

    resp_file = out_dir / "responses.jsonl"
    with resp_file.open("w", encoding="utf-8") as fh:
        for row in results:
            fh.write(json.dumps(row) + "\n")

    per_model_sum = _summarize_models(
        models,
        results,
        elapsed_by_model=elapsed_by_model,
        price_guard_by_model=price_guard_by_model,
        canonical_slugs=canonical_slugs,
    )
    balance = _fetch_openrouter_balance(api_key)
    summary_obj = {
        "mode": "SELF_CHECK_LIVE" if args.self_check else "LIVE",
        "date_utc": args.date_utc,
        "batch_salt": args.salt,
        "batch_prereg_sha256": prereg_sha256,
        "budget_tripped": guard.tripped,
        "total_calls": len(results),
        "total_cost_usd": round(guard.spent_usd, 6),
        "openrouter_balance": balance,
        "per_model": per_model_sum,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary_obj, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary_obj, indent=2))
    if args.self_check and models:
        _print_self_check_comparison(models[0]["model"], per_model_sum[models[0]["model"]], args.compare_latest or None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

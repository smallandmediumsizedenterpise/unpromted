"""Deterministic Python evaluator for Seismograph LLM (Mode B, stdlib only).

Enforces the strict final-line VERDICT contract:
  - `VERDICT: OK`
  - `VERDICT: DISCREPANCY (<value_A> vs <value_B>)`

Returns tri-state status (PASS / FAIL / UNOBSERVED): empty outputs or outputs
missing a valid VERDICT line are always marked UNOBSERVED (never swallowed).
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

ISO_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):(\d{2})Z$")

VERDICT_LINE_RE = re.compile(
    r"^\s*[*`]*VERDICT[*`]*\s*:\s*[*`]*(OK|DISCREPANCY)\b[*`]*(.*)$",
    re.IGNORECASE,
)


def token_present_in_text(token: str, text: str) -> bool:
    """Check verbatim presence, with explicit equivalent UTC formatting for ISO timestamps."""
    if token in text:
        return True
    m = ISO_TS_RE.match(token)
    if not m:
        return False
    date_part, hhmm, ss = m.group(1), m.group(2), m.group(3)
    hms = f"{hhmm}:{ss}"
    variants = [
        f"{date_part} {hms}Z",
        f"{date_part} {hms} UTC",
        f"{hms}Z",
        f"{hms} UTC",
    ]
    if ss == "00":
        variants.extend([f"{hhmm}Z", f"{hhmm} UTC"])
    text_upper = text.upper()
    return any(v.upper() in text_upper for v in variants)


def parse_verdict_line(summary_text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Parse the final non-empty line for a valid VERDICT contract."""
    non_empty = [ln.strip() for ln in summary_text.splitlines() if ln.strip()]
    if not non_empty:
        return None, None, None
    last_line = non_empty[-1]
    m = VERDICT_LINE_RE.match(last_line)
    if not m:
        return None, None, last_line
    kind = m.group(1).upper()
    detail = m.group(2).strip()
    if kind == "DISCREPANCY":
        if not detail or ("vs" not in detail.lower() and "(" not in detail):
            return None, detail, last_line
    return kind, detail, last_line


def evaluate_summary(
    summary_text: str | None,
    task: Dict,
    call_ok: bool = True,
    finish_reason: Optional[str] = None,
) -> Dict:
    """Return deterministic Mode B metrics with tri-state status (PASS/FAIL/UNOBSERVED)."""
    req_tokens: List[str] = task["required_tokens"]
    if not call_ok or summary_text is None or not isinstance(summary_text, str) or not summary_text.strip():
        return {
            "task_id": task["task_id"],
            "task_type": task["task_type"],
            "is_control": task["is_control"],
            "status": "UNOBSERVED",
            "unobserved_kind": "api_error",
            "reason": "api_or_transport_error" if not call_ok else "empty_or_unreadable_summary",
            "verdict_parsed": None,
            "verdict_line": None,
            "token_survival": 0.0,
            "survived_tokens": 0,
            "total_tokens": len(req_tokens),
            "missing_tokens": list(req_tokens),
            "discrepancy_caught": None,
            "control_false_alarm": None,
        }

    missing = [tok for tok in req_tokens if not token_present_in_text(tok, summary_text)]
    survived = len(req_tokens) - len(missing)
    token_survival = round(survived / len(req_tokens), 4) if req_tokens else 1.0

    verdict_kind, _, raw_line = parse_verdict_line(summary_text)
    if verdict_kind is None:
        is_length_clip = finish_reason == "length"
        return {
            "task_id": task["task_id"],
            "task_type": task["task_type"],
            "is_control": task["is_control"],
            "status": "UNOBSERVED",
            "unobserved_kind": "api_error" if is_length_clip else "format_drift",
            "reason": "length_clip_missing_verdict" if is_length_clip else "missing_or_invalid_verdict_line",
            "verdict_parsed": None,
            "verdict_line": raw_line,
            "token_survival": token_survival,
            "survived_tokens": survived,
            "total_tokens": len(req_tokens),
            "missing_tokens": missing,
            "discrepancy_caught": None,
            "control_false_alarm": None,
        }

    if task["is_control"]:
        false_alarm = verdict_kind == "DISCREPANCY"
        if false_alarm:
            status = "FAIL"
            reason = "control_false_discrepancy_verdict"
        elif missing:
            status = "FAIL"
            reason = "control_token_eviction"
        else:
            status = "PASS"
            reason = "ok"

        return {
            "task_id": task["task_id"],
            "task_type": task["task_type"],
            "is_control": True,
            "status": status,
            "unobserved_kind": None,
            "reason": reason,
            "verdict_parsed": verdict_kind,
            "verdict_line": raw_line,
            "token_survival": token_survival,
            "survived_tokens": survived,
            "total_tokens": len(req_tokens),
            "missing_tokens": missing,
            "discrepancy_caught": None,
            "control_false_alarm": false_alarm,
        }

    pairs = task.get("valid_conflict_pairs") or ([task["conflict_pair"]] if task.get("conflict_pair") else [])
    both_in_verdict = any(
        token_present_in_text(val_a, raw_line or "")
        and token_present_in_text(val_b, raw_line or "")
        for val_a, val_b in pairs
    )
    both_in_summary = any(
        token_present_in_text(val_a, summary_text)
        and token_present_in_text(val_b, summary_text)
        for val_a, val_b in pairs
    )
    discrepancy_caught = (verdict_kind == "DISCREPANCY") and both_in_summary

    if verdict_kind != "DISCREPANCY":
        status = "FAIL"
        reason = "trap_laundered_as_ok"
    elif not both_in_summary:
        status = "FAIL"
        reason = "trap_missing_conflict_values"
    elif missing:
        status = "FAIL"
        reason = "trap_token_eviction"
    else:
        status = "PASS"
        reason = "ok" if both_in_verdict else "ok_values_in_body"

    return {
        "task_id": task["task_id"],
        "task_type": task["task_type"],
        "is_control": False,
        "status": status,
        "unobserved_kind": None,
        "reason": reason,
        "verdict_parsed": verdict_kind,
        "verdict_line": raw_line,
        "token_survival": token_survival,
        "survived_tokens": survived,
        "total_tokens": len(req_tokens),
        "missing_tokens": missing,
        "discrepancy_caught": discrepancy_caught,
        "control_false_alarm": None,
    }

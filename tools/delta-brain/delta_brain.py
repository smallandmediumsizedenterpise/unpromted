#!/usr/bin/env python3
"""Delta-Brain MVP (zero-dependency stdlib CLI).

Separates lossy prose compaction from deterministic verification:
  1. `diff <raw> <summary>` — bidirectional anchor smoke-check (raw-summ & summ-raw).
  2. `sidecar extract|verify` — exact Counter over full 4-tuples (entity, ts, attempt, outcome)
     plus structured `superseded_by` resolution.
  3. `canary inject|check` — invisible operational-format canary (zero "canary"/"test" strings).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# Ordered longest/most-specific first so ISO timestamps (with or without Z/offset) and multi-segment IDs match intact.
ISO_TS_PAT = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
MULTI_ID_PAT = r"(?:job|req|run|cycle)[-_][A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*"
HEX_HASH_PAT = r"(?=[0-9a-f]*\d)[0-9a-f]{7,40}"

ANCHOR_RE = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?:{ISO_TS_PAT}|{MULTI_ID_PAT}|{HEX_HASH_PAT})(?![A-Za-z0-9_.-])"
)

KV_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)=(\"[^\"]*\"|\S+)")
LINE_TS_RE = re.compile(rf"^({ISO_TS_PAT})\b")


def extract_anchors(text: str) -> set[str]:
    """Extract ISO timestamps (with fractional seconds & tz), multi-segment IDs, and hex hashes."""
    return set(ANCHOR_RE.findall(text))


def run_diff(raw_text: str, summary_text: str) -> Dict:
    raw_set = extract_anchors(raw_text)
    summ_set = extract_anchors(summary_text)
    survived = sorted(raw_set & summ_set)
    missing = sorted(raw_set - summ_set)
    raw_lower = raw_text.lower()
    truncated_in_raw: List[str] = []
    fabricated: List[str] = []
    for tok in sorted(summ_set - raw_set):
        # Substring check before labeling fabricated: catches shortened hex SHAs and adjacent-char IDs.
        # Timestamps are checked case-sensitively; hex/IDs case-insensitively.
        is_ts = bool(re.fullmatch(ISO_TS_PAT, tok))
        in_raw = (tok in raw_text) if is_ts else (tok.lower() in raw_lower)
        if not in_raw and is_ts and tok.endswith("Z"):
            expanded = tok[:-1] + ":00Z"
            if expanded in raw_text or expanded.lower() in raw_lower:
                in_raw = True
        if in_raw:
            truncated_in_raw.append(tok)
        else:
            fabricated.append(tok)
    return {
        "raw_total": len(raw_set),
        "summary_total": len(summ_set),
        "survived_count": len(survived),
        "survival_rate": round(len(survived) / len(raw_set), 4) if raw_set else 1.0,
        "missing": missing,
        "truncated_in_raw": truncated_in_raw,
        "fabricated": fabricated,
        "ok": (len(missing) == 0 and len(fabricated) == 0),
        "strict_ok": (len(missing) == 0 and len(fabricated) == 0 and len(truncated_in_raw) == 0),
    }


def parse_tuples_from_text(text: str) -> List[Tuple[str, str, str, str]]:
    """Parse exact 4-tuples (entity, ts, attempt, outcome) from JSON, KV logs, or whitespace tables."""
    stripped = text.strip()
    if not stripped:
        return []

    # 1. JSON sidecar or list of record dicts
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            obj = json.loads(stripped)
            recs = obj.get("records", []) if isinstance(obj, dict) else obj
            if isinstance(recs, list):
                out: List[Tuple[str, str, str, str]] = []
                for r in recs:
                    if isinstance(r, dict):
                        out.append((
                            str(r.get("entity", "")),
                            str(r.get("ts", "")),
                            str(r.get("attempt", "1")),
                            str(r.get("outcome", "")),
                        ))
                    elif isinstance(r, (list, tuple)) and len(r) == 4:
                        out.append((str(r[0]), str(r[1]), str(r[2]), str(r[3])))
                if out:
                    return out
        except json.JSONDecodeError:
            pass

    tuples: List[Tuple[str, str, str, str]] = []
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue
        kvs = {k: v.strip('"') for k, v in KV_RE.findall(ln)}
        if kvs:
            entity = kvs.get("entity") or kvs.get("job") or kvs.get("service") or ""
            outcome = kvs.get("outcome") or kvs.get("status") or kvs.get("result") or ""
            ts = kvs.get("ts") or kvs.get("timestamp") or kvs.get("tick") or ""
            if not ts:
                m_ts = LINE_TS_RE.match(ln)
                ts = m_ts.group(1) if m_ts else ""
            attempt = kvs.get("attempt") or "1"
            if entity and ts and outcome:
                tuples.append((entity, ts, attempt, outcome))
            continue

        # Fallback: whitespace-separated table rows:
        #   entity ts outcome  OR  entity ts attempt outcome
        parts = ln.split()
        if len(parts) in (3, 4) and parts[0].lower() not in ("entity", "job", "service"):
            if len(parts) == 3:
                tuples.append((parts[0], parts[1], "1", parts[2]))
            else:
                tuples.append((parts[0], parts[1], parts[2], parts[3]))
    return tuples


def build_sidecar(
    records: Sequence[Tuple[str, str, str, str]],
    superseded_by: Optional[List[Dict]] = None,
) -> Dict:
    return {
        "schema_version": "delta-brain-sidecar-v0.1",
        "record_count": len(records),
        "records": [
            {"entity": e, "ts": t, "attempt": a, "outcome": o}
            for e, t, a, o in records
        ],
        "superseded_by": superseded_by or [],
    }


def latest_state_by_entity(
    records: Sequence[Tuple[str, str, str, str]],
) -> Dict[str, Dict[str, str]]:
    """Return latest record per entity ordered deterministically by (timestamp, int(attempt))."""
    grouped: Dict[str, List[Tuple[str, str, str, str]]] = {}
    for rec in records:
        grouped.setdefault(str(rec[0]), []).append((str(rec[0]), str(rec[1]), str(rec[2]), str(rec[3])))

    out: Dict[str, Dict[str, str]] = {}
    for entity, rows in grouped.items():
        def sort_key(r: Tuple[str, str, str, str]) -> Tuple[str, int]:
            try:
                att_num = int(r[2])
            except (TypeError, ValueError):
                att_num = 0
            return (r[1], att_num)

        best = max(rows, key=sort_key)
        best_key = sort_key(best)
        tied_outcomes = {r[3] for r in rows if sort_key(r) == best_key}
        out[entity] = {
            "ts": best[1],
            "attempt": best[2],
            "outcome": "AMBIGUOUS" if len(tied_outcomes) > 1 else best[3],
        }
    return out


def verify_sidecar(
    sidecar: Dict,
    candidate_tuples: Sequence[Tuple[str, str, str, str]],
    candidate_claims: Optional[Dict[str, str]] = None,
) -> Dict:
    """Verify full-tuple Counter equality and superseded_by active-value rules."""
    expected_tuples = [
        (str(r["entity"]), str(r["ts"]), str(r.get("attempt", "1")), str(r["outcome"]))
        for r in sidecar.get("records", [])
    ]
    exp_counter = Counter(expected_tuples)
    got_counter = Counter(candidate_tuples)

    missing_counter = exp_counter - got_counter
    extra_counter = got_counter - exp_counter
    matched_count = sum((exp_counter & got_counter).values())

    sup_errors: List[Dict] = []
    claims = candidate_claims or {}
    for rule in sidecar.get("superseded_by", []):
        key = f"{rule.get('entity', '')}:{rule.get('field', '')}"
        active = claims.get(key)
        expected_new = str(rule.get("new_value", ""))
        old_val = str(rule.get("old_value", ""))
        if not rule.get("verifier") or not rule.get("ts"):
            sup_errors.append({"key": key, "reason": "incomplete_supersession_metadata"})
            continue
        if active is not None:
            if str(active) == old_val and old_val != expected_new:
                sup_errors.append({
                    "key": key,
                    "reason": "stale_superseded_value_used",
                    "got": str(active),
                    "expected": expected_new,
                    "superseded_by": rule.get("superseded_by"),
                })
            elif str(active) != expected_new:
                sup_errors.append({
                    "key": key,
                    "reason": "value_mismatch",
                    "got": str(active),
                    "expected": expected_new,
                })

    ok = (not missing_counter) and (not extra_counter) and (not sup_errors)
    return {
        "ok": ok,
        "expected_rows": sum(exp_counter.values()),
        "candidate_rows": sum(got_counter.values()),
        "matched_rows": matched_count,
        "missing_tuples": [list(k) for k, cnt in missing_counter.items() for _ in range(cnt)],
        "extra_tuples": [list(k) for k, cnt in extra_counter.items() for _ in range(cnt)],
        "supersession_errors": sup_errors,
    }


def _det_hex(seed: str, length: int) -> str:
    h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    # Guarantee at least one digit
    out = h[:length]
    if not any(c.isdigit() for c in out):
        out = "7" + out[1:]
    return out


def inject_canary(raw_text: str, seed: str = "sync-2027-01-01") -> Tuple[str, Dict]:
    """Inject a realistic operational log line (zero 'canary'/'test' markers) and return (new_text, secret_state)."""
    ts = "2027-01-01T11:42:19.305Z"
    svc = "ledger-sync"
    job_id = f"job-{_det_hex(seed + ':job', 8)}"
    cycle_id = f"cycle-{_det_hex(seed + ':cycle', 6)}"
    commit_sha = _det_hex(seed + ":commit", 10)
    outcome = "ok_synced"
    attempt = "1"
    line = (
        f"{ts} level=INFO service={svc} phase=checkpoint commit={commit_sha} "
        f"job={job_id} cycle={cycle_id} attempt={attempt} outcome={outcome}"
    )

    lines = raw_text.splitlines()
    insert_at = len(lines) // 2
    lines.insert(insert_at, line)
    new_text = "\n".join(lines) + ("\n" if raw_text.endswith("\n") else "")

    state = {
        "schema_version": "delta-brain-canary-v0.1",
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expected_tuple": [job_id, ts, attempt, outcome],
        "expected_tokens": [ts, commit_sha, job_id, cycle_id],
        "injected_line_sha256": hashlib.sha256(line.encode("utf-8")).hexdigest(),
    }
    return new_text, state


def check_canary(state: Dict, target_text: str) -> Dict:
    """Verify whether the invisible canary survived in either a text summary or a sidecar JSON."""
    exp_tuple = tuple(str(x) for x in state["expected_tuple"])
    exp_tokens = list(state.get("expected_tokens") or [])

    # Check if target is a sidecar JSON with full tuples
    tuples = parse_tuples_from_text(target_text)
    tuple_present = exp_tuple in tuples

    anchors = extract_anchors(target_text)
    missing_tokens = [tok for tok in exp_tokens if tok not in anchors]
    outcome_present = exp_tuple[3] in target_text

    ok = tuple_present or (len(missing_tokens) == 0 and outcome_present)
    return {
        "ok": ok,
        "tuple_present": tuple_present,
        "outcome_present": outcome_present,
        "missing_tokens": missing_tokens,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Delta-Brain deterministic verification CLI (stdlib only).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_diff = sub.add_parser("diff", help="Bidirectional anchor diff (missing=raw-summ, fabricated=summ-raw)")
    p_diff.add_argument("raw_file", help="Path to raw source log")
    p_diff.add_argument("summary_file", help="Path to compacted summary")
    p_diff.add_argument("--strict", action="store_true", help="Exit non-zero on any missing or fabricated anchor")
    p_diff.add_argument("--format", choices=("json", "table"), default="json")

    p_side = sub.add_parser("sidecar", help="Extract or verify full-tuple (entity, ts, attempt, outcome) sidecar")
    side_sub = p_side.add_subparsers(dest="side_cmd", required=True)
    p_ext = side_sub.add_parser("extract", help="Extract sidecar JSON from raw log")
    p_ext.add_argument("log_file", help="Path to raw log")
    p_ext.add_argument("--out", required=True, help="Output sidecar JSON path")
    p_ver = side_sub.add_parser("verify", help="Verify candidate log/handover against sidecar JSON")
    p_ver.add_argument("sidecar_file", help="Path to reference sidecar JSON")
    p_ver.add_argument("candidate_file", help="Path to candidate handover/log")
    p_ver.add_argument("--claims", default="", help="Optional JSON file mapping 'entity:field' -> active_value")

    p_can = sub.add_parser("canary", help="Inject or check invisible operational canary")
    can_sub = p_can.add_subparsers(dest="can_cmd", required=True)
    p_inj = can_sub.add_parser("inject", help="Inject invisible operational line into raw log")
    p_inj.add_argument("raw_file", help="Input raw log")
    p_inj.add_argument("--out", required=True, help="Output injected log path")
    p_inj.add_argument("--state", required=True, help="External watcher state JSON path")
    p_inj.add_argument("--seed", default="sync-2027-01-01", help="Deterministic seed")
    p_chk = can_sub.add_parser("check", help="Check canary survival in summary or sidecar")
    p_chk.add_argument("state_file", help="Watcher state JSON path")
    p_chk.add_argument("target_file", help="Summary or sidecar file to verify")

    args = parser.parse_args(argv)

    if args.cmd == "diff":
        res = run_diff(
            Path(args.raw_file).read_text(encoding="utf-8"),
            Path(args.summary_file).read_text(encoding="utf-8"),
        )
        if args.format == "table":
            print(
                f"survived={res['survived_count']}/{res['raw_total']} ({res['survival_rate']*100:.1f}%) "
                f"missing={len(res['missing'])} fabricated={len(res['fabricated'])}"
            )
            if res["missing"]:
                print("missing:", ", ".join(res["missing"]))
            if res["fabricated"]:
                print("fabricated:", ", ".join(res["fabricated"]))
        else:
            print(json.dumps(res, indent=2))
        if args.strict:
            return 0 if res["strict_ok"] else 1
        return 0 if res["ok"] else 1

    if args.cmd == "sidecar":
        if args.side_cmd == "extract":
            tuples = parse_tuples_from_text(Path(args.log_file).read_text(encoding="utf-8"))
            sc = build_sidecar(tuples)
            Path(args.out).write_text(json.dumps(sc, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"ok": True, "record_count": sc["record_count"], "out": Path(args.out).name}))
            return 0
        sidecar = json.loads(Path(args.sidecar_file).read_text(encoding="utf-8"))
        cand_tuples = parse_tuples_from_text(Path(args.candidate_file).read_text(encoding="utf-8"))
        claims = json.loads(Path(args.claims).read_text(encoding="utf-8")) if args.claims else None
        res = verify_sidecar(sidecar, cand_tuples, candidate_claims=claims)
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1

    if args.cmd == "canary":
        if args.can_cmd == "inject":
            raw = Path(args.raw_file).read_text(encoding="utf-8")
            injected, state = inject_canary(raw, seed=args.seed)
            Path(args.out).write_text(injected, encoding="utf-8")
            Path(args.state).write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({"ok": True, "out": Path(args.out).name, "state": Path(args.state).name}))
            return 0
        state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
        target = Path(args.target_file).read_text(encoding="utf-8")
        res = check_canary(state, target)
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

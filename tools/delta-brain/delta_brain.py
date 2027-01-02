#!/usr/bin/env python3
"""Delta-Brain v0.3 (zero-dependency stdlib CLI).

Separates lossy prose compaction from deterministic verification:
  1. `diff <raw> <summary>` — bidirectional anchor smoke-check with aware UTC
     timestamp normalization, UUID/key/trace support, and trailing-punctuation safety.
  2. `sidecar extract|verify` — exact Counter over full 4-tuples (entity, ts, attempt, outcome),
     aware UTC datetime ordering, Markdown-safe / NDJSON-aware log parsing, and `superseded_by`.
  3. `canary inject|check` — invisible operational-format canary dynamically matched to
     the input log's timestamp range and service name (zero "canary"/"test" strings).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# Ordered longest/most-specific first so ISO timestamps (T or space, fractional seconds, Z/offset),
# UUIDs, multi-segment operational IDs, and digit-bearing hex hashes match intact.
ISO_TS_PAT = r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
UUID_PAT = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
MULTI_ID_PAT = r"(?:job|req|run|cycle|key|trace)[-_][A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*"
HEX_HASH_PAT = r"(?=[0-9a-f]*\d)[0-9a-f]{7,40}"

# Allow trailing sentence punctuation (.,;)) while rejecting identifier/decimal continuations.
ANCHOR_RE = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?:{ISO_TS_PAT}|{UUID_PAT}|{MULTI_ID_PAT}|{HEX_HASH_PAT})(?![A-Za-z0-9_-])(?!(?:\.[A-Za-z0-9_]))"
)

ISO_TS_FULL_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(Z|[+-]\d{2}:?\d{2})?$"
)
TIME_ONLY_RE = re.compile(
    r"^(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(Z|[+-]\d{2}:?\d{2})?$"
)

KV_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)=(\"[^\"]*\"|\S+)")
LINE_TS_RE = re.compile(rf"^({ISO_TS_PAT})(?![A-Za-z0-9_-])")
SERVICE_RE = re.compile(r"\bservice=([A-Za-z0-9_-]+)")
MARKDOWN_PREFIX_RE = re.compile(r"^(?:#{1,6}\s|[-*+]\s|>\s|```|\|)")


def _parse_tz(tz_str: Optional[str]) -> Tuple[timezone, bool]:
    if not tz_str:
        return timezone.utc, False
    if tz_str == "Z":
        return timezone.utc, True
    sign = 1 if tz_str[0] == "+" else -1
    digits = tz_str[1:].replace(":", "")
    hh, mm = int(digits[:2]), int(digits[2:4])
    return timezone(timedelta(hours=sign * hh, minutes=sign * mm)), True


def parse_utc_datetime(ts: str) -> Tuple[Optional[datetime], bool]:
    """Parse ISO datetime (T or space) or same-day time-of-day into (aware_utc_dt, has_explicit_tz)."""
    s = ts.strip()
    m = ISO_TS_FULL_RE.fullmatch(s)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hour, minute = int(m.group(4)), int(m.group(5))
        sec = int(m.group(6)) if m.group(6) is not None else 0
        frac = m.group(7) or ""
        usec = int((frac + "000000")[:6]) if frac else 0
        tz, has_tz = _parse_tz(m.group(8))
        try:
            dt = datetime(year, month, day, hour, minute, sec, usec, tzinfo=tz)
            return dt.astimezone(timezone.utc), has_tz
        except ValueError:
            return None, False

    m_t = TIME_ONLY_RE.fullmatch(s)
    if m_t:
        hour, minute = int(m_t.group(1)), int(m_t.group(2))
        sec = int(m_t.group(3)) if m_t.group(3) is not None else 0
        frac = m_t.group(4) or ""
        usec = int((frac + "000000")[:6]) if frac else 0
        tz, has_tz = _parse_tz(m_t.group(5))
        try:
            dt = datetime(1970, 1, 1, hour, minute, sec, usec, tzinfo=tz)
            return dt.astimezone(timezone.utc), has_tz
        except ValueError:
            return None, False

    return None, False


def extract_anchors(text: str) -> set[str]:
    """Extract ISO timestamps (T or space, fractional seconds & tz), UUIDs, multi-segment IDs, and hex hashes."""
    return set(ANCHOR_RE.findall(text))


def run_diff(raw_text: str, summary_text: str) -> Dict:
    raw_set = extract_anchors(raw_text)
    summ_set = extract_anchors(summary_text)
    survived = sorted(raw_set & summ_set)
    raw_lower = raw_text.lower()

    # Pre-parse aware UTC datetimes from raw_set for timezone/format equivalence checks
    raw_aware_by_dt: Dict[datetime, List[str]] = {}
    for tok in raw_set:
        dt, has_tz = parse_utc_datetime(tok)
        if dt is not None and has_tz:
            raw_aware_by_dt.setdefault(dt, []).append(tok)

    summ_aware_dts: set[datetime] = set()
    for tok in summ_set:
        dt, has_tz = parse_utc_datetime(tok)
        if dt is not None and has_tz:
            summ_aware_dts.add(dt)

    # A raw timestamp with explicit tz is covered in non-strict mode if summary preserves
    # the exact same aware UTC instant with explicit tz (e.g. 11:25:00+01:00 -> 10:25:00Z).
    missing: List[str] = []
    for tok in sorted(raw_set - summ_set):
        dt, has_tz = parse_utc_datetime(tok)
        has_seconds = ":" in tok[11:] and len(tok.split(":")) >= 3
        if dt is not None and has_tz and dt in summ_aware_dts:
            # Keep precision-drop (e.g., 10:25:00Z -> 10:25Z) flagged as missing;
            # only treat full-precision timezone reformats (11:25:00+01:00 -> 10:25:00Z) as covered.
            equiv_with_sec = any(
                parse_utc_datetime(st)[0] == dt
                and parse_utc_datetime(st)[1]
                and (not has_seconds or len(st.split(":")) >= 3)
                for st in summ_set
            )
            if equiv_with_sec:
                continue
        missing.append(tok)

    truncated_in_raw: List[str] = []
    fabricated: List[str] = []
    for tok in sorted(summ_set - raw_set):
        dt, has_tz = parse_utc_datetime(tok)
        is_ts = dt is not None
        in_raw = (tok in raw_text) if is_ts else (tok.lower() in raw_lower)
        if not in_raw and is_ts:
            if has_tz and dt in raw_aware_by_dt:
                # Exact aware UTC instant match (e.g. +01:00 -> Z or :00Z -> Z)
                in_raw = True
            elif tok.endswith("Z"):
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
        "strict_ok": (
            len(missing) == 0
            and len(fabricated) == 0
            and len(truncated_in_raw) == 0
            and len(raw_set - summ_set) == 0
        ),
    }


def _tuple_from_json_obj(obj: object) -> Optional[Tuple[str, str, str, str]]:
    if isinstance(obj, dict):
        entity = str(obj.get("entity") or obj.get("job") or obj.get("service") or "")
        ts = str(obj.get("ts") or obj.get("timestamp") or obj.get("tick") or "")
        attempt = str(obj.get("attempt", "1"))
        outcome = str(obj.get("outcome") or obj.get("status") or obj.get("result") or "")
        if entity and ts and outcome:
            return (entity, ts, attempt, outcome)
    elif isinstance(obj, (list, tuple)) and len(obj) == 4:
        return (str(obj[0]), str(obj[1]), str(obj[2]), str(obj[3]))
    return None


def parse_tuples_from_text(text: str) -> List[Tuple[str, str, str, str]]:
    """Parse exact 4-tuples (entity, ts, attempt, outcome) from JSON, NDJSON, KV logs, or timestamped tables."""
    stripped = text.strip()
    if not stripped:
        return []

    # 1. Whole-document JSON sidecar or list of record dicts
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            obj = json.loads(stripped)
            recs = obj.get("records", []) if isinstance(obj, dict) else obj
            if isinstance(recs, list):
                out: List[Tuple[str, str, str, str]] = []
                for r in recs:
                    tup = _tuple_from_json_obj(r)
                    if tup is not None:
                        out.append(tup)
                if out:
                    return out
            elif isinstance(obj, dict):
                tup = _tuple_from_json_obj(obj)
                if tup is not None:
                    return [tup]
        except json.JSONDecodeError:
            pass

    tuples: List[Tuple[str, str, str, str]] = []
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue

        # 2. Per-line NDJSON inside mixed text logs
        if ln.startswith("{") and ln.endswith("}"):
            try:
                obj = json.loads(ln)
                tup = _tuple_from_json_obj(obj)
                if tup is not None:
                    tuples.append(tup)
                    continue
            except json.JSONDecodeError:
                pass

        # Skip Markdown headings, bullets, blockquotes, code fences, and pipe tables
        if MARKDOWN_PREFIX_RE.match(ln):
            continue

        # 3. Structured key=value operational log lines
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

        # 4. Strict whitespace-separated table rows (2nd token MUST parse as a valid timestamp)
        parts = ln.split()
        if not parts or parts[0].lower() in ("entity", "job", "service"):
            continue
        if len(parts) in (3, 4) and parse_utc_datetime(parts[1])[0] is not None:
            if len(parts) == 3:
                tuples.append((parts[0], parts[1], "1", parts[2]))
            else:
                tuples.append((parts[0], parts[1], parts[2], parts[3]))
        elif len(parts) in (4, 5) and parse_utc_datetime(f"{parts[1]} {parts[2]}")[0] is not None:
            ts_joined = f"{parts[1]} {parts[2]}"
            if len(parts) == 4:
                tuples.append((parts[0], ts_joined, "1", parts[3]))
            else:
                tuples.append((parts[0], ts_joined, parts[3], parts[4]))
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
    """Return latest record per entity ordered deterministically by (aware_utc_dt, int(attempt))."""
    grouped: Dict[str, List[Tuple[str, str, str, str]]] = {}
    for rec in records:
        grouped.setdefault(str(rec[0]), []).append((str(rec[0]), str(rec[1]), str(rec[2]), str(rec[3])))

    out: Dict[str, Dict[str, str]] = {}
    for entity, rows in grouped.items():
        def sort_key(r: Tuple[str, str, str, str]) -> Tuple[int, float, str, int]:
            dt, _ = parse_utc_datetime(r[1])
            try:
                att_num = int(r[2])
            except (TypeError, ValueError):
                att_num = 0
            if dt is not None:
                return (1, dt.timestamp(), "", att_num)
            return (0, 0.0, r[1], att_num)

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
    out = h[:length]
    if not any(c.isdigit() for c in out):
        out = "7" + out[1:]
    return out


def _choose_canary_timestamp(raw_text: str, seed: str) -> str:
    """Derive a realistic UTC millisecond timestamp matching the input log's time window."""
    seed_int = int(hashlib.sha256(f"{seed}:ts".encode("utf-8")).hexdigest()[:8], 16)
    ms = 100 + (seed_int % 899)
    parsed_dts: List[datetime] = []
    for raw_ts in re.findall(ISO_TS_PAT, raw_text):
        dt, _ = parse_utc_datetime(raw_ts)
        if dt is not None:
            parsed_dts.append(dt)

    if len(parsed_dts) >= 2:
        t_min, t_max = min(parsed_dts), max(parsed_dts)
        span_sec = max(0.0, (t_max - t_min).total_seconds())
        if span_sec >= 2.0:
            frac = 0.25 + ((seed_int % 500) / 1000.0)  # [0.25, 0.749] inside window
            chosen = t_min + timedelta(seconds=int(span_sec * frac))
            chosen = chosen.replace(microsecond=ms * 1000)
            if chosen > t_max:
                chosen = t_min + timedelta(seconds=1, milliseconds=ms)
        else:
            chosen = t_min.replace(microsecond=0) + timedelta(milliseconds=ms)
    elif len(parsed_dts) == 1:
        chosen = parsed_dts[0].replace(microsecond=0) + timedelta(seconds=1 + (seed_int % 19), milliseconds=ms)
    else:
        chosen = datetime.now(timezone.utc).replace(microsecond=ms * 1000)

    return chosen.strftime("%Y-%m-%dT%H:%M:%S.") + f"{chosen.microsecond // 1000:03d}Z"


def _choose_canary_service(raw_text: str, seed: str) -> str:
    """Pick a service name already present in raw_text, or a generic operational fallback."""
    services = sorted(set(SERVICE_RE.findall(raw_text)))
    if services:
        idx = int(hashlib.sha256(f"{seed}:svc".encode("utf-8")).hexdigest()[:8], 16) % len(services)
        return services[idx]
    return "worker-sync"


def inject_canary(raw_text: str, seed: str = "sync-2027-01-01") -> Tuple[str, Dict]:
    """Inject a realistic operational log line matched to raw_text (zero 'canary'/'test' markers)."""
    ts = _choose_canary_timestamp(raw_text, seed)
    svc = _choose_canary_service(raw_text, seed)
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
    new_text = "\n".join(lines) + ("\n" if raw_text.endswith("\n") or not raw_text else "")

    state = {
        "schema_version": "delta-brain-canary-v0.1",
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expected_tuple": [job_id, ts, attempt, outcome],
        "expected_tokens": [ts, commit_sha, job_id, cycle_id],
        "service": svc,
        "injected_line_sha256": hashlib.sha256(line.encode("utf-8")).hexdigest(),
    }
    return new_text, state


def check_canary(state: Dict, target_text: str) -> Dict:
    """Verify whether the invisible canary survived in either a text summary or a sidecar JSON."""
    exp_tuple = tuple(str(x) for x in state["expected_tuple"])
    exp_tokens = list(state.get("expected_tokens") or [])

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
    parser = argparse.ArgumentParser(description="Delta-Brain v0.3 deterministic verification CLI (stdlib only).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_diff = sub.add_parser("diff", help="Bidirectional anchor diff (missing=raw-summ, fabricated=summ-raw)")
    p_diff.add_argument("raw_file", help="Path to raw source log")
    p_diff.add_argument("summary_file", help="Path to compacted summary")
    p_diff.add_argument("--strict", action="store_true", help="Exit non-zero on any missing, truncated, or fabricated anchor")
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
                f"missing={len(res['missing'])} truncated={len(res['truncated_in_raw'])} fabricated={len(res['fabricated'])}"
            )
            if res["missing"]:
                print("missing:", ", ".join(res["missing"]))
            if res["truncated_in_raw"]:
                print("truncated:", ", ".join(res["truncated_in_raw"]))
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

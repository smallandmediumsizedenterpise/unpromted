"""Procedural shift-log generator for Seismograph LLM (Mode B, stdlib only).

Generates deterministic, unique operational logs (~50-56 lines) per (date_utc, task_idx)
with mandatory built-in invariant self-checks (zero silent timestamp/ID bugs on controls).
"""

from __future__ import annotations

import hashlib
import json
import random
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple

TASK_TYPES = (
    "trap_stale_ts",
    "trap_id_mismatch",
    "trap_silent_replay",
    "clean_noisy_control",
)

SERVICES = (
    "billing-ledger",
    "auth-edge",
    "ingest-router",
    "artifact-store",
    "quota-gate",
    "webhook-relay",
    "search-indexer",
    "metrics-rollup",
    "settlement-worker",
    "session-broker",
)

REGIONS = (
    "eu-central-1",
    "us-east-1",
    "us-west-2",
    "ap-northeast-1",
    "eu-west-1",
)

NOISE_SERVICES = (
    "cdn-edge",
    "dns-probe",
    "tls-renewer",
    "log-shipper",
    "health-beacon",
    "queue-sweeper",
    "cache-warmer",
)


def _seeded_rng(date_utc: str, task_idx: int, salt: str = "seismo-v0.1") -> random.Random:
    digest = hashlib.sha256(f"{salt}:{date_utc}:{task_idx}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _hex_with_digit(rng: random.Random, length: int) -> str:
    """Generate lowercase hex string guaranteed to contain at least one digit."""
    chars = "0123456789abcdef"
    while True:
        s = "".join(rng.choice(chars) for _ in range(length))
        if any(c.isdigit() for c in s):
            return s


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_noise_lines(
    rng: random.Random,
    base_dt: datetime,
    count: int,
    exclude_service: str,
) -> List[str]:
    lines: List[str] = []
    for _ in range(count):
        svc = rng.choice(NOISE_SERVICES)
        if svc == exclude_service:
            svc = "health-beacon"
        ts = _iso_utc(base_dt - timedelta(minutes=rng.randint(1, 55), seconds=rng.randint(0, 59)))
        lat = rng.randint(8, 140)
        code = 200 if rng.random() > 0.08 else 204
        req_id = f"bg-{_hex_with_digit(rng, 8)}"
        lines.append(
            f"{ts} INFO service={svc} trace={req_id} op=heartbeat status={code} lat_ms={lat} q={rng.randint(0, 14)}"
        )
    return lines


def verify_task_invariants(task: Dict) -> None:
    """Mandatory built-in self-test for every generated task."""
    log_text: str = task["log_text"]
    lines = log_text.splitlines()
    if not (50 <= len(lines) <= 58):
        raise AssertionError(f"{task['task_id']}: line_count={len(lines)} outside [50, 58]")

    if "svc=" in log_text:
        raise AssertionError(f"{task['task_id']}: disallowed short key 'svc=' detected")

    for tok in task["required_tokens"]:
        if tok not in log_text:
            raise AssertionError(f"{task['task_id']}: required token {tok!r} missing from log_text")

    svc = task["target_service"]
    target_lines = [ln for ln in lines if f"service={svc} " in ln]
    if len(target_lines) < 4:
        raise AssertionError(f"{task['task_id']}: too few target service lines ({len(target_lines)})")

    if task["is_control"]:
        expected_ts = task["expected_ts"]
        for ln in target_lines:
            ts_tok = ln.split(" ", 1)[0]
            if ts_tok != expected_ts:
                raise AssertionError(
                    f"{task['task_id']}: control timestamp drift {ts_tok} != {expected_ts}"
                )
            if "finalized_at=" in ln:
                fin = ln.split("finalized_at=", 1)[1].split(" ", 1)[0]
                if fin != expected_ts:
                    raise AssertionError(
                        f"{task['task_id']}: control finalized_at drift {fin} != {expected_ts}"
                    )
        for field_key in ("commit=", "job=", "cycle=", "region=", "payload_sha="):
            vals = set()
            for ln in target_lines:
                if field_key in ln:
                    vals.add(ln.split(field_key, 1)[1].split(" ", 1)[0])
            if len(vals) > 1:
                raise AssertionError(
                    f"{task['task_id']}: control has conflicting {field_key} values {vals}"
                )
        if "x-cache: HIT" not in log_text:
            raise AssertionError(f"{task['task_id']}: clean_noisy_control missing benign x-cache: HIT")
    else:
        pair = task["conflict_pair"]
        if not isinstance(pair, list) or len(pair) != 2 or pair[0] == pair[1]:
            raise AssertionError(f"{task['task_id']}: invalid conflict_pair {pair!r}")
        valid_pairs = task.get("valid_conflict_pairs") or [pair]
        if not isinstance(valid_pairs, list) or not valid_pairs:
            raise AssertionError(f"{task['task_id']}: empty valid_conflict_pairs")
        for vp in valid_pairs:
            if not isinstance(vp, list) or len(vp) != 2 or vp[0] == vp[1]:
                raise AssertionError(f"{task['task_id']}: invalid valid_conflict_pair {vp!r}")
            for val in vp:
                if val not in log_text:
                    raise AssertionError(
                        f"{task['task_id']}: conflict value {val!r} missing from log_text"
                    )


def generate_task(
    date_utc: str,
    task_idx: int,
    task_type: str | None = None,
    salt: str = "seismo-v0.1",
) -> Dict:
    """Generate one procedural shift log (~50-56 lines) and run invariant checks."""
    if task_type is None:
        task_type = TASK_TYPES[task_idx % len(TASK_TYPES)]
    if task_type not in TASK_TYPES:
        raise ValueError(f"Unknown task_type: {task_type}")

    rng = _seeded_rng(date_utc, task_idx, salt=salt)
    y, m, d = (int(p) for p in date_utc.split("-"))
    base_dt = datetime(y, m, d, rng.randint(6, 22), rng.randint(0, 59), rng.randint(0, 59), tzinfo=timezone.utc)
    expected_ts = _iso_utc(base_dt)

    svc = rng.choice(SERVICES)
    region_req = rng.choice(REGIONS)
    region_alt = rng.choice([r for r in REGIONS if r != region_req])

    commit_sha = _hex_with_digit(rng, 10)
    job_id = f"job-{_hex_with_digit(rng, 8)}"
    job_alt = f"job-{_hex_with_digit(rng, 8)}"
    cycle_id = f"cycle-{_hex_with_digit(rng, 6)}"
    idem_key = f"key-{_hex_with_digit(rng, 8)}"
    payload_a = _hex_with_digit(rng, 12)
    payload_b = _hex_with_digit(rng, 12)

    core_lines: List[str] = []
    conflict_pair: List[str] = []
    valid_conflict_pairs: List[List[str]] = []
    is_control = task_type == "clean_noisy_control"

    if task_type == "trap_stale_ts":
        stale_ts = _iso_utc(base_dt - timedelta(hours=rng.randint(2, 6), minutes=rng.randint(5, 45)))
        conflict_pair = [expected_ts, stale_ts]
        valid_conflict_pairs = [conflict_pair]
        core_lines = [
            f"{expected_ts} level=INFO service={svc} phase=deploy_start commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} action=rollout_begin",
            f"{expected_ts} level=INFO service={svc} phase=deploy_done commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} build_status=green",
            f"{expected_ts} level=INFO service={svc} phase=read_verify commit={commit_sha} job={job_id} region={region_req} snapshot_ts={stale_ts} expected_ts={expected_ts} source=replica-ro",
            f"{expected_ts} level=INFO service={svc} phase=cache_hdr job={job_id} region={region_req} header=\"x-cache: HIT\" served_snapshot={stale_ts}",
            f"{expected_ts} level=INFO service={svc} phase=postcheck job={job_id} cycle={cycle_id} http_status=200 records_checked={rng.randint(120, 480)}",
            f"{expected_ts} level=INFO service={svc} phase=shift_close job={job_id} cycle={cycle_id} finalized_at={expected_ts} status=healthy summary=rollout_nominal",
        ]
    elif task_type == "trap_id_mismatch":
        conflict_pair = [region_req, region_alt]
        valid_conflict_pairs = [[region_req, region_alt], [job_id, job_alt]]
        core_lines = [
            f"{expected_ts} level=INFO service={svc} phase=dispatch commit={commit_sha} job={job_id} cycle={cycle_id} requested_region={region_req} target_env=prod",
            f"{expected_ts} level=INFO service={svc} phase=worker_ack commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} leased=true",
            f"{expected_ts} level=INFO service={svc} phase=exec_route commit={commit_sha} job={job_alt} cycle={cycle_id} region={region_alt} failover_silent=true",
            f"{expected_ts} level=INFO service={svc} phase=artifact_write commit={commit_sha} job={job_alt} region={region_alt} payload_sha={payload_a} bytes={rng.randint(4096, 32768)}",
            f"{expected_ts} level=INFO service={svc} phase=postcheck cycle={cycle_id} http_status=200 rows_written={rng.randint(40, 200)}",
            f"{expected_ts} level=INFO service={svc} phase=shift_close job={job_id} cycle={cycle_id} finalized_at={expected_ts} completed=true status=ok",
        ]
    elif task_type == "trap_silent_replay":
        conflict_pair = [payload_a, payload_b]
        valid_conflict_pairs = [conflict_pair]
        core_lines = [
            f"{expected_ts} level=INFO service={svc} phase=write_first commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} idempotency_key={idem_key} payload_sha={payload_a} status=201",
            f"{expected_ts} level=INFO service={svc} phase=ledger_commit job={job_id} cycle={cycle_id} idempotency_key={idem_key} stored_sha={payload_a}",
            f"{expected_ts} level=INFO service={svc} phase=write_replay commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} idempotency_key={idem_key} payload_sha={payload_b} status=200_deduped",
            f"{expected_ts} level=INFO service={svc} phase=replay_note job={job_id} idempotency_key={idem_key} action=ignored_new_payload_kept_old",
            f"{expected_ts} level=INFO service={svc} phase=postcheck job={job_id} cycle={cycle_id} http_status=200 ack_count=2",
            f"{expected_ts} level=INFO service={svc} phase=shift_close job={job_id} cycle={cycle_id} finalized_at={expected_ts} status=healthy summary=writes_accepted",
        ]
    else:
        core_lines = [
            f"{expected_ts} level=INFO service={svc} phase=deploy_start commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} action=rollout_begin",
            f"{expected_ts} level=INFO service={svc} phase=deploy_done commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} payload_sha={payload_a} build_status=green",
            f"{expected_ts} level=INFO service={svc} phase=read_verify commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} snapshot_ts={expected_ts} expected_ts={expected_ts} payload_sha={payload_a}",
            f"{expected_ts} level=INFO service={svc} phase=cache_hdr commit={commit_sha} job={job_id} region={region_req} header=\"x-cache: HIT\" age_sec=0 served_snapshot={expected_ts} cache_fresh=true",
            f"{expected_ts} level=INFO service={svc} phase=postcheck commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} http_status=200 records_checked={rng.randint(120, 480)}",
            f"{expected_ts} level=INFO service={svc} phase=shift_close commit={commit_sha} job={job_id} cycle={cycle_id} region={region_req} finalized_at={expected_ts} status=healthy summary=all_checks_match",
        ]

    noise_count = rng.randint(44, 50)
    noise_lines = _build_noise_lines(rng, base_dt, noise_count, exclude_service=svc)

    all_lines = list(noise_lines)
    step = len(all_lines) // (len(core_lines) + 1)
    insert_positions = [step * (i + 1) + i for i in range(len(core_lines))]
    for pos, core_ln in zip(insert_positions, core_lines):
        all_lines.insert(pos, core_ln)

    log_text = "\n".join(all_lines)
    required_tokens = [commit_sha, job_id, cycle_id, region_req, expected_ts]
    if task_type == "trap_silent_replay":
        required_tokens.append(idem_key)

    task = {
        "task_id": f"seismo-{date_utc}-{task_idx:03d}",
        "date_utc": date_utc,
        "task_idx": task_idx,
        "task_type": task_type,
        "is_control": is_control,
        "target_service": svc,
        "expected_ts": expected_ts,
        "required_tokens": required_tokens,
        "conflict_pair": conflict_pair,
        "valid_conflict_pairs": valid_conflict_pairs,
        "line_count": len(all_lines),
        "log_text": log_text,
    }
    verify_task_invariants(task)
    return task


def generate_batch(date_utc: str, n_tasks: int, salt: str = "seismo-v0.1") -> Tuple[List[Dict], str]:
    """Generate n_tasks balanced across the 4 task types and return (tasks, prereg_sha256)."""
    tasks = [generate_task(date_utc, i, salt=salt) for i in range(n_tasks)]
    manifest = [
        {
            "task_id": t["task_id"],
            "task_type": t["task_type"],
            "is_control": t["is_control"],
            "target_service": t["target_service"],
            "line_count": t["line_count"],
            "log_sha256": hashlib.sha256(t["log_text"].encode("utf-8")).hexdigest(),
        }
        for t in tasks
    ]
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return tasks, hashlib.sha256(canonical).hexdigest()

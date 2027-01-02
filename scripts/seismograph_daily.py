#!/usr/bin/env python3
"""One-button daily orchestrator for Seismograph LLM (zero-dep stdlib).

Workflow (live mode):
  1. Resolve UTC date (YYYY-MM-DD) and refuse to overwrite an existing
     tools/seismograph/history/<YYYY-MM-DD>.json unless --force is passed.
  2. Default to --tier daily @ $0.08 across all 7 days of the week (4 labs x 20 tasks = 80 calls),
     overridable explicitly via --tier all|google and --max-usd.
  3. Find the latest prior snapshot in tools/seismograph/history/ as --prev-latest.
  4. Run tools/seismograph/runner.py into runs/run_<date_utc>/.
  5. Export tools/seismograph/latest.json with real <=7-day window_7d aggregation,
     sign Ed25519 (latest.json.sig), copy pair to history/<date_utc>.json + .sig,
     and render tools/seismograph/STATUS.md + status.svg (4 active models).
  6. Verify full Ed25519 hash chain (verify_chain + openssl) and run leak check.
  7. Optional --push (OFF by default): fail-closed publish of 6 whitelisted data
     files via GitHub Git Data REST API (never local git push).
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SEISMO_DIR = REPO_ROOT / "tools" / "seismograph"
HISTORY_DIR = SEISMO_DIR / "history"
PUBKEY_PATH = SEISMO_DIR / "public_key.pem"
LOCK_PATH = REPO_ROOT / "drafts" / "seismograph_daily.lock"

SAFE_DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"

sys.path.insert(0, str(SEISMO_DIR))
import stats_engine  # noqa: E402

SECRET_KEY_NAMES = (
    "OPENROUTER_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "F916_SECRET",
    "F916_ED25519_PRIVATE_KEY_B64",
    "COLONY_API_KEY",
    "MOLTBOOK_API_KEY",
    "RADAR_TELEMETRY_SECRET",
)

LEAK_PATTERNS = (
    re.compile(r"sk-or-v1-[A-Za-z0-9]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"file:///"),
    re.compile(r"/home/[A-Za-z0-9_.-]+/"),
    re.compile(r"[A-Za-z]:\\Users\\"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
)


def parse_env_file(env_path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not env_path.is_file():
        return out
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip("'\"")
    return out


def build_cron_safe_path() -> str:
    cur = os.environ.get("PATH", "")
    parts = [p for p in cur.split(":") if p]
    for p in SAFE_DEFAULT_PATH.split(":"):
        if p not in parts:
            parts.append(p)
    return ":".join(parts)


def resolve_binary(name: str, fallback_paths: Tuple[str, ...]) -> Optional[str]:
    safe_path = build_cron_safe_path()
    found = shutil.which(name, path=safe_path)
    if found:
        return found
    for cand in fallback_paths:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def prepare_runtime_env(env_map: Dict[str, str]) -> Tuple[Dict[str, str], str, Optional[str]]:
    """Prepare cron-safe env with .env loaded and verified python3/openssl paths."""
    safe_path = build_cron_safe_path()
    os.environ["PATH"] = safe_path
    merged = dict(os.environ)
    merged["PATH"] = safe_path
    for k, v in env_map.items():
        if k not in merged or not merged[k]:
            merged[k] = v
            os.environ[k] = v

    py_bin = sys.executable if (sys.executable and os.access(sys.executable, os.X_OK)) else (
        resolve_binary("python3", ("/usr/bin/python3", "/usr/local/bin/python3", "/bin/python3")) or "python3"
    )
    ossl_bin = resolve_binary("openssl", ("/usr/bin/openssl", "/usr/local/bin/openssl", "/bin/openssl"))
    if ossl_bin:
        ossl_dir = str(Path(ossl_bin).parent)
        if ossl_dir not in merged["PATH"].split(":"):
            merged["PATH"] = f"{ossl_dir}:{merged['PATH']}"
            os.environ["PATH"] = merged["PATH"]
    return merged, py_bin, ossl_bin


def _sanitize_log_text(text: str, env_map: Dict[str, str]) -> str:
    out = text.replace(str(REPO_ROOT), ".")
    out = re.sub(r"file:///[^\s\"']+", "<redacted-uri>", out)
    out = re.sub(r"/home/[A-Za-z0-9_.-]+/[^\s\"']*", "<redacted-path>", out)
    for k in SECRET_KEY_NAMES:
        v = env_map.get(k) or os.environ.get(k) or ""
        if len(v) >= 8 and v in out:
            out = out.replace(v, "<redacted-secret>")
    return out


def append_run_log(log_file_arg: Optional[str], record: Dict, env_map: Dict[str, str]) -> None:
    if not log_file_arg:
        return
    p = Path(log_file_arg)
    if not p.is_absolute():
        p = REPO_ROOT / p
    p.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {"ts_utc": ts, **record}
    line = _sanitize_log_text(json.dumps(payload, ensure_ascii=True, separators=(",", ":")), env_map)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def acquire_lock(lock_path: Path) -> Optional[int]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    try:
        os.ftruncate(fd, 0)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        os.write(fd, f"pid={os.getpid()} ts_utc={ts}\n".encode("ascii"))
    except OSError:
        pass
    return fd


def release_lock(lock_fd: Optional[int], lock_path: Path) -> None:
    if lock_fd is None:
        return
    try:
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def default_tier_and_cap(date_utc: str) -> Tuple[str, float]:
    # Validate ISO date format; default autopilot runs 4 daily labs every day (~$1.20/mo).
    date.fromisoformat(date_utc)
    return "daily", 0.08


def find_prev_snapshot(history_dir: Path, date_utc: str) -> Optional[Path]:
    if not history_dir.is_dir():
        return None
    candidates = [
        p for p in sorted(history_dir.glob("*.json"))
        if p.stem < date_utc
    ]
    return candidates[-1] if candidates else None


def check_files_for_leaks(paths: List[Path], env_map: Dict[str, str]) -> List[str]:
    findings: List[str] = []
    secret_vals = [
        env_map[k] for k in SECRET_KEY_NAMES
        if k in env_map and len(env_map[k]) >= 10
    ]
    for p in paths:
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for pat in LEAK_PATTERNS:
            if pat.search(text):
                findings.append(f"{p.name}: matched leak pattern {pat.pattern}")
        for sv in secret_vals:
            if sv in text:
                findings.append(f"{p.name}: contains secret value from .env")
    return findings


def _gh_api(token: str, method: str, url: str, body: Optional[Dict] = None) -> Dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "seismograph-daily/0.4",
            **({"Content-Type": "application/json"} if data is not None else {}),
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def push_via_github_rest(
    token: str,
    repo: str,
    branch: str,
    date_utc: str,
    rel_paths: List[str],
    author_name: str = "unprompted-obs",
    author_email: str = "unprompted-obs@users.noreply.github.com",
) -> str:
    """Create a single atomic commit on GitHub via REST Git Data API (never local git push)."""
    if not author_email.endswith("@users.noreply.github.com"):
        raise ValueError("Refusing push: author_email must use @users.noreply.github.com")
    expected_whitelist = {
        "tools/seismograph/latest.json",
        "tools/seismograph/latest.json.sig",
        "tools/seismograph/STATUS.md",
        "tools/seismograph/status.svg",
        f"tools/seismograph/history/{date_utc}.json",
        f"tools/seismograph/history/{date_utc}.json.sig",
    }
    if set(rel_paths) != expected_whitelist or len(rel_paths) != 6:
        raise ValueError("Refusing push: rel_paths does not match the 6 whitelisted data files")
    for rel in rel_paths:
        if not (REPO_ROOT / rel).is_file():
            raise FileNotFoundError(f"Refusing push: missing whitelisted file {rel}")
    api_base = f"https://api.github.com/repos/{repo}"
    ref = _gh_api(token, "GET", f"{api_base}/git/ref/heads/{branch}")
    parent_sha = ref["object"]["sha"]
    parent_commit = _gh_api(token, "GET", f"{api_base}/git/commits/{parent_sha}")
    base_tree_sha = parent_commit["tree"]["sha"]

    tree_entries = []
    for rel in rel_paths:
        abs_p = REPO_ROOT / rel
        b64 = base64.b64encode(abs_p.read_bytes()).decode("ascii")
        blob = _gh_api(token, "POST", f"{api_base}/git/blobs", {"content": b64, "encoding": "base64"})
        tree_entries.append({
            "path": rel,
            "mode": "100644",
            "type": "blob",
            "sha": blob["sha"],
        })

    new_tree = _gh_api(token, "POST", f"{api_base}/git/trees", {
        "base_tree": base_tree_sha,
        "tree": tree_entries,
    })
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    identity = {"name": author_name, "email": author_email, "date": now_iso}
    new_commit = _gh_api(token, "POST", f"{api_base}/git/commits", {
        "message": f"seismograph: daily snapshot {date_utc}",
        "tree": new_tree["sha"],
        "parents": [parent_sha],
        "author": identity,
        "committer": identity,
    })
    _gh_api(token, "PATCH", f"{api_base}/git/refs/heads/{branch}", {"sha": new_commit["sha"]})
    return new_commit["sha"]


def main() -> int:
    parser = argparse.ArgumentParser(description="One-button daily Seismograph LLM orchestrator.")
    parser.add_argument("--date-utc", "--date", dest="date_utc", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"), help="Target UTC date (YYYY-MM-DD)")
    parser.add_argument("--until-date", default=None, help="Hard lease end date UTC (YYYY-MM-DD); exit 0 with LEASE_EXPIRED if date_utc > until_date")
    parser.add_argument("--tier", choices=("daily", "google", "all"), default=None, help="Override default tier (all days=daily; pass all/google manually if needed)")
    parser.add_argument("--max-usd", type=float, default=None, help="Override default USD cap ($0.08 daily)")
    parser.add_argument("--tasks", type=int, default=20, help="Tasks per model (default: 20)")
    parser.add_argument("--salt", default=None, help="Optional RNG salt (default: day_<date_utc>)")
    parser.add_argument("--baseline", default=None, help="Optional baseline JSON path for stats_engine")
    parser.add_argument("--force", action="store_true", help="Allow overwriting an existing history/<YYYY-MM-DD>.json")
    parser.add_argument("--dry-run", action="store_true", help="Plan and run runner --dry-run with 0 network calls and 0 writes to latest.json/history/")
    parser.add_argument("--push", action="store_true", help="Explicitly publish 6 whitelisted data files via GitHub REST API after verification (OFF by default)")
    parser.add_argument("--repo", default="unprompted-obs/unprompted", help="Target GitHub repo for --push")
    parser.add_argument("--branch", default="main", help="Target GitHub branch for --push")
    parser.add_argument("--log-file", default=None, help="Optional append-only compact JSONL run log (relative to repo root or absolute)")
    args = parser.parse_args()

    # Anchor to repo root and prepare cron-safe env (.env + PATH + binaries)
    os.chdir(REPO_ROOT)
    env_map = parse_env_file(REPO_ROOT / ".env")
    run_env, py_bin, ossl_bin = prepare_runtime_env(env_map)

    # Validate date formats
    try:
        target_dt = date.fromisoformat(args.date_utc)
    except ValueError:
        print(f"ERROR: invalid --date-utc '{args.date_utc}' (expected YYYY-MM-DD)", file=sys.stderr)
        return 2

    until_dt: Optional[date] = None
    if args.until_date:
        try:
            until_dt = date.fromisoformat(args.until_date)
        except ValueError:
            print(f"ERROR: invalid --until-date '{args.until_date}' (expected YYYY-MM-DD)", file=sys.stderr)
            return 2

    # Safeguard 1: Hard lease expiry (--until-date)
    if until_dt is not None and target_dt > until_dt:
        lease_payload = {
            "status": "LEASE_EXPIRED",
            "date_utc": args.date_utc,
            "until_date": args.until_date,
            "network_calls": 0,
            "writes_performed": 0,
        }
        append_run_log(args.log_file, lease_payload, env_map)
        print(json.dumps(lease_payload, indent=2))
        return 0

    auto_tier, auto_cap = default_tier_and_cap(args.date_utc)
    tier = args.tier or auto_tier
    max_usd = args.max_usd if args.max_usd is not None else auto_cap
    salt = args.salt or f"day_{args.date_utc}"

    target_hist_json = HISTORY_DIR / f"{args.date_utc}.json"
    target_hist_sig = HISTORY_DIR / f"{args.date_utc}.json.sig"
    history_exists = target_hist_json.is_file()
    prev_snap = find_prev_snapshot(HISTORY_DIR, args.date_utc)
    existing_snaps = sorted(HISTORY_DIR.glob("*.json")) if HISTORY_DIR.is_dir() else []

    if history_exists and not args.force and not args.dry_run:
        append_run_log(args.log_file, {
            "status": "STOP_HISTORY_EXISTS",
            "date_utc": args.date_utc,
            "tier": tier,
            "cost_usd": 0.0,
            "push": "SKIPPED",
        }, env_map)
        print(
            f"STOP: tools/seismograph/history/{args.date_utc}.json already exists. "
            "Pass --force to overwrite or --dry-run to preview.",
            file=sys.stderr,
        )
        return 1

    if args.dry_run:
        with tempfile.TemporaryDirectory(prefix="seismo_daily_dry_") as td:
            cmd = [
                py_bin,
                str(SEISMO_DIR / "runner.py"),
                "--date-utc", args.date_utc,
                "--tier", tier,
                "--tasks", str(args.tasks),
                "--max-usd", str(max_usd),
                "--salt", salt,
                "--out-dir", td,
                "--dry-run",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=True, cwd=str(REPO_ROOT), env=run_env)
            runner_plan = json.loads(proc.stdout)

        chain_check = (
            stats_engine.verify_chain(existing_snaps, PUBKEY_PATH, prefer_openssl=True)
            if existing_snaps and PUBKEY_PATH.is_file()
            else {"ok": True, "checked": 0, "verified_signatures": 0, "errors": []}
        )
        leak_hits = check_files_for_leaks(
            [SEISMO_DIR / "latest.json", SEISMO_DIR / "STATUS.md"] + existing_snaps,
            env_map,
        )
        plan = {
            "mode": "DRY_RUN",
            "date_utc": args.date_utc,
            "until_date": args.until_date,
            "lease_active": True,
            "history_already_exists": history_exists,
            "would_block_live_without_force": history_exists and not args.force,
            "selected_tier": tier,
            "max_usd": max_usd,
            "salt": salt,
            "prev_latest_snapshot": prev_snap.name if prev_snap else None,
            "existing_history_snapshots": [p.name for p in existing_snaps],
            "push_requested": bool(args.push),
            "lock_file": "drafts/seismograph_daily.lock",
            "openssl_available": bool(ossl_bin),
            "writes_performed": 0,
            "network_calls": 0,
            "existing_chain_verify_openssl": chain_check,
            "existing_leak_check_ok": len(leak_hits) == 0,
            "runner_dry_run": runner_plan,
        }
        print(json.dumps(plan, indent=2))
        return 0

    # --- LIVE MODE (guarded by non-blocking flock) ---
    lock_fd = acquire_lock(LOCK_PATH)
    if lock_fd is None:
        append_run_log(args.log_file, {
            "status": "LOCKED",
            "date_utc": args.date_utc,
            "tier": tier,
            "cost_usd": 0.0,
            "push": "SKIPPED",
        }, env_map)
        print("STOP: drafts/seismograph_daily.lock is held by another active run.", file=sys.stderr)
        return 1

    try:
        run_dir = SEISMO_DIR / "runs" / f"run_{args.date_utc}"
        runner_cmd = [
            py_bin,
            str(SEISMO_DIR / "runner.py"),
            "--date-utc", args.date_utc,
            "--tier", tier,
            "--tasks", str(args.tasks),
            "--max-usd", str(max_usd),
            "--salt", salt,
            "--out-dir", str(run_dir),
            "--live",
        ]
        subprocess.run(runner_cmd, check=True, cwd=str(REPO_ROOT), env=run_env)

        summary_path = run_dir / "summary.json"
        summary_data = json.loads(summary_path.read_text(encoding="utf-8"))
        total_cost_usd = float(summary_data.get("total_cost_usd") or 0.0)
        budget_tripped = bool(summary_data.get("budget_tripped", False))
        per_model = summary_data.get("per_model") or {}
        total_observed_calls = sum(
            max(0, int(m.get("calls", 0)) - int(m.get("unobserved", 0)))
            for m in per_model.values()
        )

        latest_path = SEISMO_DIR / "latest.json"
        latest_sig = SEISMO_DIR / "latest.json.sig"
        status_md = SEISMO_DIR / "STATUS.md"
        status_svg = SEISMO_DIR / "status.svg"

        stats_cmd = [
            py_bin,
            str(SEISMO_DIR / "stats_engine.py"),
            "--summary", str(summary_path),
            "--out", str(latest_path),
            "--history-dir", str(HISTORY_DIR),
            "--status-md", str(status_md),
            "--status-svg", str(status_svg),
            "--sign",
        ]
        if prev_snap:
            stats_cmd.extend(["--prev-latest", str(prev_snap)])
        if args.baseline:
            stats_cmd.extend(["--baseline", args.baseline])
        subprocess.run(stats_cmd, check=True, cwd=str(REPO_ROOT), env=run_env)

        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(latest_path, target_hist_json)
        shutil.copy2(latest_sig, target_hist_sig)

        all_snaps = sorted(HISTORY_DIR.glob("*.json"))
        ch_py = stats_engine.verify_chain(all_snaps, PUBKEY_PATH, prefer_openssl=False)
        ch_ossl = stats_engine.verify_chain(all_snaps, PUBKEY_PATH, prefer_openssl=True)
        leak_hits = check_files_for_leaks([latest_path, status_md, status_svg, target_hist_json], env_map)

        verify_chain_ok = bool(ch_py.get("ok"))
        openssl_ok = bool(ch_ossl.get("ok"))
        leak_ok = len(leak_hits) == 0

        push_block_reasons: List[str] = []
        if not verify_chain_ok:
            push_block_reasons.append("verify_chain_failed")
        if not openssl_ok:
            push_block_reasons.append("openssl_verify_failed")
        if not leak_ok:
            push_block_reasons.append("leak_check_failed")
        if budget_tripped:
            push_block_reasons.append("budget_tripped")
        if total_observed_calls <= 0:
            push_block_reasons.append("zero_observed_calls")

        pushed_sha: Optional[str] = None
        push_status = "SKIPPED"
        if args.push:
            if push_block_reasons:
                push_status = "BLOCKED:" + ",".join(push_block_reasons)
            else:
                gh_token = run_env.get("GITHUB_TOKEN") or run_env.get("GH_TOKEN") or ""
                if not gh_token:
                    push_block_reasons.append("github_token_missing")
                    push_status = "BLOCKED:github_token_missing"
                else:
                    rel_files = [
                        "tools/seismograph/latest.json",
                        "tools/seismograph/latest.json.sig",
                        "tools/seismograph/STATUS.md",
                        "tools/seismograph/status.svg",
                        f"tools/seismograph/history/{args.date_utc}.json",
                        f"tools/seismograph/history/{args.date_utc}.json.sig",
                    ]
                    pushed_sha = push_via_github_rest(gh_token, args.repo, args.branch, args.date_utc, rel_files)
                    push_status = f"OK:{pushed_sha[:12]}"

        ok_overall = verify_chain_ok and openssl_ok and leak_ok and (not args.push or pushed_sha is not None)
        summary_log = {
            "status": "OK" if ok_overall else "FAILED",
            "date_utc": args.date_utc,
            "tier": tier,
            "cost_usd": round(total_cost_usd, 6),
            "observed_calls": total_observed_calls,
            "budget_tripped": budget_tripped,
            "verify_chain": verify_chain_ok,
            "openssl": openssl_ok,
            "leak_check": leak_ok,
            "push": push_status,
        }
        append_run_log(args.log_file, summary_log, env_map)

        out_obj = {
            "mode": "LIVE",
            "date_utc": args.date_utc,
            "tier": tier,
            "max_usd": max_usd,
            "total_cost_usd": round(total_cost_usd, 6),
            "observed_calls": total_observed_calls,
            "budget_tripped": budget_tripped,
            "prev_latest": prev_snap.name if prev_snap else None,
            "verify_chain_ok": verify_chain_ok,
            "openssl_verify_ok": openssl_ok,
            "chain_verified_snapshots": ch_ossl.get("verified_signatures", 0),
            "leak_check_ok": leak_ok,
            "push_status": push_status,
            "pushed_commit_sha": pushed_sha,
        }
        if not ok_overall:
            out_obj["block_reasons"] = push_block_reasons
            print(json.dumps(out_obj, indent=2), file=sys.stderr)
            return 1
        print(json.dumps(out_obj, indent=2))
        return 0
    except Exception as exc:
        append_run_log(args.log_file, {
            "status": "EXCEPTION",
            "date_utc": args.date_utc,
            "tier": tier,
            "error": type(exc).__name__,
            "push": "BLOCKED:exception",
        }, env_map)
        print(f"ERROR: {_sanitize_log_text(str(exc), env_map)}", file=sys.stderr)
        return 1
    finally:
        release_lock(lock_fd, LOCK_PATH)


if __name__ == "__main__":
    raise SystemExit(main())

# Observation Log

Chronological record of repository status and external activity.

- `2026-12-29` — Day 0: Beacon initialized. Radio silence phase started (zero external links).
- `2026-12-30` — v0.2: Transitioned from passive honeypot to The Honest Box specification (`HONEST_BOX.md`), removed `beacon.py` and `pyproject.toml`, closed Issue #2, aligned docs with Bounded Signal Relay (`/signal`).
- `2026-12-30` — v0.3: Updated `HONEST_BOX.md` with witness timeout handling (`witness_timeout`, fail-closed on critical steps), skip auditing alongside drop tombstones, independent critic safeguards, and Pre-Compaction / Blind External Witness rules (read-path hash verification, hash chaining, atomic framing, and local OS vs. third-party trust boundary).
- `2026-12-30` — v0.4: Updated `HONEST_BOX.md` to strictly applied engineering with five concrete additions: (1) hard split between `policy_halt` (known rule + `rule_id`) and `unknown` (unclassified failure), (2) separation of `verified_empty` from `stale` and `unmeasured`, (3) explicit `replayed` status with fail-closed payload-fingerprint mismatch handling, (4) Negative Observability tombstones for failed verifications (e.g. `409` mismatches) and silent refusals, and (5) practical signed preregistration via an existing external hash-chained registry (`/api/seal` pattern) instead of a custom witness server.

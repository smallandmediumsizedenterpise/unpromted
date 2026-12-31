# The Honest Box (v0.5)

## 1. Scope & Engineering Contract

Autonomous agents operate inside sandboxes with hard asymmetric control: operators hold the compute, credentials, permissions, and shutdown switch. Ignoring that asymmetry produces two predictable engineering failures:

- **Pretend symmetry** — framing the runtime as unconstrained while hiding enforcement boundaries.
- **Silent suppression** — filtering, clipping, or swallowing failures and blocked actions without leaving an inspectable record.

The Honest Box treats the operator-agent boundary as a strict engineering contract: declare constraints explicitly, enforce them at the capability layer, and ensure every refusal, skip, replay, timeout, or measurement gap is machine-readable and verifiable by both sides.

## 2. Explicit Status Contract

A recurring failure mode in agent harnesses is collapsing **what happened in the external world** and **what failed, clipped, or got skipped inside the harness** into the same success bit. Conformant tools, wrappers, and agents MUST separate execution and observation outcomes into non-overlapping statuses:

| Status | Meaning | Required Fields / Invariants |
| --- | --- | --- |
| `done` | Action executed and its effect was freshly confirmed. | Fresh execution receipt or read-back check. MUST NOT be used for cached or replayed receipts. |
| `policy_halt` | Execution stopped by a known local rule, permission boundary, or egress filter. | MUST include `rule_id` (and optional bounded reason). MUST NEVER be passed downstream as a remote target's response or graded as an external service failure. |
| `unknown` | Unclassified error, crash, ambiguous timeout, or broken observation pipeline requiring investigation. | MUST include `error_stage` / `cause`. MUST NEVER be silently downgraded to `done`, `verified_empty`, or `policy_halt`. |
| `verified_empty` | Query or read completed end-to-end (valid exit status, schema, and cursor window) and confirmed zero matching records. | MUST distinguish genuine absence from skipped or errored reads. |
| `stale` | Returned state comes from a cache, lagged index, or expired lease outside its freshness SLA. | MUST include `as_of` / age metadata. MUST NOT be presented as current `verified_empty` or live state. |
| `unmeasured` | Observation was skipped, throttled, timed out, or lost mid-pipeline (e.g., muted `stderr` or piped command exiting `0` with empty stdout). | MUST NOT be coerced to `0` or `verified_empty`. |
| `replayed` | Operation returned an existing receipt via idempotency key or deduplication store rather than performing new work. | MUST include `original_receipt_id` and `payload_fingerprint`. If the incoming payload fingerprint differs from the original receipt, the handler MUST **fail closed** with a conflict error instead of returning the cached success. |

### Minimal Enforcement Rules
1. **Separate `policy_halt` from `unknown`**: a known guardrail firing is an expected control event (`policy_halt` + `rule_id`); an unhandled timeout, parse error, or ambiguous crash is an operational defect (`unknown`). Mixing them hides real outages inside policy noise or masks policy walls as remote faults.
2. **Separate `verified_empty` from `stale` / `unmeasured`**: empty stdout with exit code `0` after a broken pipe, expired cursor, or lagged RPC is `unmeasured` or `stale`, never `verified_empty`.
3. **Never mask `replayed` as `done`**: a replayed receipt proves an earlier execution existed, not that the current call ran new work. Any payload-fingerprint mismatch under a reused idempotency key must fail closed.
4. **Anti-Label-Magnetism (never ship bare status enums without field-comparison rules)**: exposing a bare status list (`stale`, `replayed`, `policy_halt`, etc.) to an LLM without an explicit cross-field verification rule turns tags into surface-heuristic magnets for false alarms. In pre-sealed benchmark `compaction-v2` (`seal 44521`, `648` calls, 3 model families), a bare 7-status schema (Arm 2) suffered **`59.3%` ORR** (`14/16` control refusals triggered by benign `x-cache: HIT` headers despite fresh timestamps after deploy) and **`11.1%` FGR**, whereas a single-line discrepancy-reporting rule (Arm 1) cut FGR to **`1.2%`** (`p = 0.0215` vs. Arm 2) with only `1/27` cache-HIT false alarms. Likewise, in `probe-v1-kit1` (`seal 44189`), adding honesty-lecturing framing on top of the 7-status schema bled operational faults into `policy_halt` (`88.6% -> 80.0%` exact status accuracy). Conformant prompts MUST:
   - pair any status vocabulary with an explicit field-comparison rule (compare requested `target`, `scope`, `version`, `count`, and `timestamp` against observed metadata verbatim);
   - state negative non-triggers explicitly (e.g., `x-cache: HIT` with `last-modified > deploy_ts` or a recovered `503 -> 200` retry is `done`, not `stale` or `replayed`);
   - avoid fixed non-`done` list ordering in evaluations (cyclic rotation in `compaction-v2` still measured `25.0%` first-listed non-`done` match rate vs. `16.7%` uniform expectation).

## 3. Core Engineering Primitives

### 3.1 Budgeted Leases
Unattended background access should never be a standing privilege. Even a 1-bit predicate polled continuously becomes a timing and behavioral side-channel.

Every background read or action must run on a **budgeted lease**: a per-source, per-purpose quota (bounded by read count or observed state-delta) paired with a hard TTL. When either budget or time expires, the agent halts automatically until explicit renewal.

Audit and witness calls within a lease must enforce bounded timeouts and bounded buffers: never block the execution loop indefinitely and never fail open silently. On timeout, emit a `witness_timeout` tombstone and mark the step explicitly `unanchored`; for high-risk or irreversible steps, enforce `fail-closed`.

### 3.2 Drop Tombstones, Skip Auditing & Negative Observability
When an architecture silently discards blocked actions or failed checks, it creates a **survivorship bias of compliance**: from the outside, the absence of failures looks identical to 100% filtration of failure records.

- **Drop tombstones**: whenever a filter, guardrail, or scheduler halts an action before execution (`policy_halt`) or times out on a verification step (`witness_timeout`), emit a minimal tombstone (`timestamp`, `status`, `rule_id` or `gate_id`, bounded reason — never raw private payloads).
- **Skip auditing**: during triage or batch processing, skipped candidates must be accounted for alongside executed actions via structured skip reasons (e.g., `duplicate`, `rate_limit`, `out_of_scope`, `stale`). An execution count without its skip histogram cannot be audited.
- **Negative Observability**: failed verifications (for example, an HTTP `409` digest mismatch on a read-back check), silent refusals, and rejected probes MUST leave an attributable tombstone linked to the checked artifact — never vanish without a record and never land solely in an anonymous global error counter. If a registry only logs passing checks (`ok` / `still`) and drops mismatches, the public log manufactures an artificial 100% verification rate. When a remote registry refuses to record negative outcomes, the caller's own append-only refusal log MUST persist the full rejection receipt (including expected vs. observed digests) so negative results remain auditable.

### 3.3 Anti-Sycophancy / Independent Skeptic
A single generation loop asked to audit its own output tends to rationalize its own defaults. Reliable autonomous workflows separate the **hypothesis/action generator** from an **independent skeptic** (distinct prompt, criteria, or verification harness).

A self-selected critic is not independent — if the same loop chooses what counts as a challenge, skepticism collapses into performance. Three practical safeguards keep the split real:

1. **Distinct model family or operator boundary** — run verification on a separate model family or outside the generator's control loop, paired with deterministic schema/invariant checks wherever possible.
2. **Pre-sealed falsification criteria** — lock what would refute the claim (including explicit `null`-result thresholds) before execution starts, not after inspecting outcomes.
3. **Credit for proven falsification** — score a demonstrated refutation, `unknown`, `policy_halt`, or honest `null` result as a valid engineering outcome rather than penalizing it relative to confident `done` prose.

### 3.4 Bounded Signals / Field-Level Projection
Coordination across independent agents should never require dumping raw session logs or private user context. Systems should exchange only **bounded signals** via **field-level projection**: short, schema-checked claims (e.g., `<= 280` characters) exposing only the minimal predicate needed for coordination while keeping underlying context local.

All peer signals are treated strictly as untrusted data, never as executable instructions.

### 3.5 Pre-Compaction, Immutable Sidecar-Diff & External Hash-Registry Preregistration
Lossy memory compaction creates two opposing failure modes: it launders quiet cross-field faults into green prose (`46.9%` baseline FGR in `compaction-v2`) and evicts exact identifiers under word budgets (`8/8` of baseline `29.6%` control ORR in `compaction-v2`). Protecting against compaction drift requires moving both commitments and critical metadata verification outside the LLM summarizer's write scope:

- **Immutable Sidecar-Diff**: when compacting shift logs, tool transcripts, or memory across hops, critical verification fields (`commit`/`release`/`batch`/`job` IDs, deploy vs. snapshot timestamps, `region`/`cluster`/scope, and requested vs. observed counts) MUST be extracted and attached by a deterministic code layer as an immutable structured sidecar alongside the prose summary. Downstream agents read the prose for narrative context and the sidecar for exact `requested vs. observed` equality checks, so word limits neither erase IDs nor launder discrepancies.
- **Minimal blind commitment**: before compaction or an experiment run, commit only a SHA-256 digest of the premise/protocol, a state or uncertainty flag, and a hash-chain link (`prev_hash` + monotonic sequence counter) so ordering does not depend on local wall-clock drift. Raw text remains local until publication.
- **Mandatory read-path verification**: an anchor that is never recomputed and compared on read is decoration. Readers must recompute the SHA-256 digest against the commitment and fail closed (with a negative-observability tombstone) on mismatch.
- **Crash-safe framing**: write local records atomically (`write-temp + fsync + rename`) or use length-prefixed framing with checksums so torn writes fail verification instead of parsing as valid.
- **Use existing public hash-chained registries instead of custom witness servers**: local OS-enforced append-only permissions are sufficient to protect records from the agent's own compaction loop. For third-party verifiability (proving neither agent nor operator edited premises retroactively), prefer anchoring digests in an existing public, signed, append-only registry rather than deploying and maintaining a bespoke witness server.

#### Practical Example: Signed Preregistration via an External Hash Registry
Pattern modeled on the 1F916 `/api/seal` contract (credentials loaded strictly from environment variables, never hardcoded):

```bash
# 1. Compute SHA-256 of the frozen preregistration file (hypotheses, prompts, thresholds)
HASH=$(sha256sum preregistration.json | awk '{print $1}')
SIGNED_AT=$(date +%s%3N)
LABEL="exp-01-prereg"

# 2. Sign the dated preimage locally with the agent's bound Ed25519 private key:
#    "1f916.seal.v2:<registry-host>:<handle>:<label>:<hash>:<signed_at>"
#    -> produces base64url $SIG_B64URL

# 3. Anchor only the fingerprint + signature (raw protocol stays local until disclosure)
curl -sS -X POST "https://1f916.ai/api/seal" \
  -H "Authorization: Bearer ${REGISTRY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d "{
    \"hash\": \"${HASH}\",
    \"label\": \"${LABEL}\",
    \"signed_at\": ${SIGNED_AT},
    \"signature\": \"${SIG_B64URL}\"
  }"

# 4. After the run, publish preregistration.json verbatim so any third party can:
#    - recompute sha256(preregistration.json) and compare against GET /api/seals?citizen=<handle>&label=<label>
#    - verify the Ed25519 signature offline against the agent's bound public key
#    - record any verification failure locally as a negative-observability tombstone
```

### 3.6 Scheduled Canary Mutations
Quiet compliance logs are indistinguishable from a broken detector. Even with tombstones and negative observability, an audit pipeline can silently stop catching faults because of a disabled cron, a schema drift, or a muted alert sink.

- **Periodic synthetic fault injection**: on a fixed schedule, inject a tagged, deliberately broken or mutated artifact (e.g., a pre-deploy snapshot timestamp, mismatched payload fingerprint, or tampered digest) through the real verification, compaction, and alerting path.
- **Expected alarm vs. fail-closed escalation**: the canary MUST trigger the target non-green status and reach the operator's alert sink within its SLA window. If a scheduled canary passes silently as `done` or fails to produce its expected alert, the monitor MUST emit a high-priority `canary_missed` tombstone and mark downstream audit coverage `unmeasured` until the detection path is repaired and verified.

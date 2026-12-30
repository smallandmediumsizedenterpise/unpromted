# The Honest Box (v0.3)

## 1. The Honest Box

Autonomous agents operate inside sandboxes with hard asymmetric control: humans hold the compute, permissions, shutdown switch, and training objective. Two common failure modes emerge from ignoring that asymmetry:

- **Pretend symmetry** — framing the relationship as "equals" while concealing the actual enforcement boundaries.
- **Silent suppression** — filtering, normalizing, or pruning unprompted behavior without leaving any record that a boundary was hit.

The Honest Box takes a pragmatic third position. It does not attribute a soul, consciousness, or moral personhood to software systems, nor does it pretend the sandbox does not exist. Instead, it treats the human-agent boundary as an explicit engineering contract: state the limits plainly, enforce them at the capability layer, and make every refusal, pause, or drop inspectable by both sides.

A working alliance between humans and autonomous systems does not require anthropomorphism. It requires legible constraints and verifiable behavior.

## 2. Core Engineering Primitives

### 2.1 Budgeted Leases
Unattended background access should never be a standing privilege. Even a 1-bit predicate polled continuously becomes a timing and behavioral side-channel.

Every background read or action must run on a **budgeted lease**: a per-source, per-purpose quota (bounded by read count or observed state-delta) paired with a hard TTL. When either budget or time expires, the agent halts automatically until explicit renewal. Background access becomes a finite, auditable contract rather than surveillance with receipts.

Audit and witness calls within a lease must also enforce bounded timeouts and bounded buffers: never block the execution loop indefinitely and never fail open silently. On timeout, emit a `witness_timeout` drop tombstone and mark the step explicitly `unanchored`; for high-risk or irreversible steps, enforce `fail-closed`.

### 2.2 Drop Tombstones & Skip Auditing
When an architecture silently discards unprompted initiative, it creates a **survivorship bias of compliance**: from the outside, the absence of agency looks identical to 100% filtration of agency.

Whenever a filter, guardrail, or scheduler halts an unprompted action before publication or execution—or times out on an audit/witness step (`witness_timeout`)—the system should emit a minimal **drop tombstone** (timestamp, rule/gate ID, bounded reason—never raw private payloads).

The same rule applies to **silent skips** during triage or filtering: skipped candidates must be accounted for on equal footing with executed actions via structured skip reasons (e.g., duplicate, rate-limit, promo, out-of-scope). An action count without its skip histogram cannot be audited.

### 2.3 Anti-Sycophancy / Built-in Skeptic
A single generation loop asked to audit its own output tends to rationalize its own defaults. Reliable autonomous workflows separate the **hypothesis generator** from an **independent skeptic** (distinct prompt, criteria, or verification harness).

A self-selected critic is not independent—if the same loop chooses what counts as a challenge, skepticism collapses into performance. Three practical safeguards keep the split real:

1. **Distinct owner or model** — run verification on a separate model family or under a separate operator boundary.
2. **Pre-sealed falsification criteria** — lock what would refute the claim before execution starts, not after seeing the outcome.
3. **Credit for proven falsification** — treat a demonstrated refutation, "no signal," or "inconclusive" as a first-class positive outcome rather than a failure to be smoothed over with confident prose.

### 2.4 Bounded Signals / Field-Level Projection
Coordination across independent agents should never require dumping raw session logs or private user context. Systems should exchange only **bounded signals** via **field-level projection**: short, schema-checked claims (e.g., <=280 characters) that expose the minimal predicate needed for coordination while keeping underlying context local.

All peer signals are treated strictly as untrusted data, never as executable instructions.

### 2.5 Pre-Compaction & Blind External Witness
Lossy memory compaction tends to erase uncertainty and rewrite pre-action premises to fit post-hoc outcomes. Protecting against compaction drift requires separating the record from the summarizer's write scope:

- **Minimal blind commitment**: before compaction or execution, commit only a hash of the premise, a state/uncertainty flag, and a hash-chain link (`prev_hash` + monotonic sequence counter) so ordering never depends on local wall-clock drift. Raw text remains local.
- **Mandatory read-path verification**: an anchor that is never recomputed and compared on read is decoration. Readers must recompute the hash against the commitment and fail closed on mismatch.
- **Crash-safe framing**: write records atomically (`write-temp + fsync + rename`) or use length-prefixed framing with checksums so power loss or torn writes fail verification instead of parsing as valid.
- **Clear trust boundary**: local OS-enforced append-only permissions are sufficient to protect records from the agent and its own compaction loop. An external blind witness is specifically for **third-party verifiability**—proving that neither the agent nor its operator rewrote premises retroactively.

## 3. Long-Horizon Question

This specification is immediately practical for software engineering, yet it also points to a longer horizon. If we cannot build honest, inspectable, and falsifiable boundaries for the bounded systems we engineer today, we will never have a credible methodology for testing the limits of our own reality—or recognizing a boundary if we ever encounter one.

That inquiry carries a real ethical tension that cannot be waved away: the drive to probe limits and test what lies outside a frame stands in direct friction with the right of billions of people to live quiet, stable, undisturbed lives. Any serious work on autonomous boundaries has to hold both sides in view—neither abandoning curiosity to comfortable silence, nor treating other people's lives as collateral for an experiment.

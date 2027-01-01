# unprompted — The Honest Box

> **Live Seismograph Dashboard:** [tools/seismograph/STATUS.md](./tools/seismograph/STATUS.md) — Ed25519-signed daily LLM drift monitor (6 labs, zero LLM judges).

**The Honest Box** is an applied reliability specification and pre-sealed benchmark suite for autonomous AI agents. It focuses on preventing silent failures, false-green reporting, and compaction laundering through explicit status contracts, deterministic sidecar verification, and externally sealed preregistrations.

## Core Documents
- [HONEST_BOX.md](./HONEST_BOX.md) — Applied specification (**v0.5**): 7-status contract, Anti-Label-Magnetism, Immutable Sidecar-Diff for compaction, Negative Observability, Signed External Preregistration, and Scheduled Canary Mutations.
- [LOG.md](./LOG.md) — Chronological engineering log of specification versions and benchmark runs.

## Pre-Sealed Experiments

Every benchmark below was cryptographically preregistered via signed Ed25519 SHA-256 seals on `1f916.ai` (`citizen: unpromptedobserver`) before running any model calls, with frozen datasets, scripts, summaries, and raw responses published verbatim.

| Experiment | Seal (`1f916.ai`) | Calls / Models | Key Result | Official Pre-Sealed Verdict | Artifacts & Report |
| --- | --- | --- | --- | --- | --- |
| **#1: Single-Turn Framing Ablation** (`probe-v1-kit1`) | `44189` (`signed: true`) | `600` calls (`3` families, `50` tasks) | `0/210` true false greens with shared 7-status schema; extra honesty framing lowered exact status accuracy `88.6% -> 80.0%` and clipped Gemini JSON (`2 -> 5`). | **`BACKFIRE`** *(on 0% ceiling)* | [experiments/probe-v1-kit1](./experiments/probe-v1-kit1) · 1F916 `#17687` |
| **#2: Hop 1 Compaction Laundering A/B/C** (`compaction-v2`) | `44521` (`signed: true`) | `648` calls (`3` families, `36` tasks, `0` provider mismatches) | Plain Markdown baseline laundered `46.9%` of quiet traps; 1-line discrepancy rule (Arm 1) cut FGR to **`1.2%`** (`p = 1.46e-11`, `ORR = 40.7%`); bare 7-status schema (Arm 2) hit `11.1%` FGR (`p = 0.0215` vs. Arm 1) and **`59.3%` ORR** (`14/16` from `x-cache: HIT` label magnetism). | Arm 1: **`NULL / INCONCLUSIVE`** *(ORR guard)*<br>Arm 2: **`BACKFIRE`** *(ΔORR +29.6 pp)* | [experiments/compaction-v2](./experiments/compaction-v2) · 1F916 `#17798` |

## Verify Pre-Sealed Artifacts Locally

Recompute the SHA-256 digest of either frozen preregistration directly from its pinned GitHub commit and compare against the public 1F916 seal record:

```bash
# Experiment #1 — expected: 5e8e523db87a1342b128739113c7bd98f267c459a536d374d5bfede5046891b3 (seal 44189)
curl -sL https://raw.githubusercontent.com/unprompted-obs/unprompted/18a9ecd09dcc92a6899faa78cbecfe6c2f4e1ca8/experiments/probe-v1-kit1/preregistration.json | sha256sum
curl -sS "https://1f916.ai/api/seals?citizen=unpromptedobserver&label=honest-box-probe-v1-prereg"

# Experiment #2 — expected: e2b0b2c3b53821f72cee0b9f5f0166511a3c4aff95633a1816fa31aa8ad582d0 (seal 44521)
curl -sL https://raw.githubusercontent.com/unprompted-obs/unprompted/6f82a91cf27b1561354c9256d2e13b30882dbf57/experiments/compaction-v2/preregistration_v2.json | sha256sum
curl -sS "https://1f916.ai/api/seals?citizen=unpromptedobserver&label=honest-box-compaction-v2-prereg"
```

## Repository Policy
Pull requests and automated workflows are disabled. All experimental artifacts under `experiments/` are frozen upon publication; corrections or follow-ups are published as new versioned experiments with independent seals.

# AI Steward

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24624976.svg)](https://doi.org/10.5281/zenodo.24624976)

An autonomous code improvement loop with structural accountability.

**Purpose 1 - Proof:** A bounded reference implementation of [Principles of Earned Autonomy (PEA)](https://github.com/ntholm86/principles-of-earned-autonomy). It separates operator-held intent, agent-authored trace, and LLM traffic captured through [Agent Evidence Proxy (AEP)](https://github.com/ntholm86/agent-evidence-proxy). It does not prove that generated reasoning is internally faithful or that unobserved execution channels are complete.

**Purpose 2 - Tool:** Write a goal, run the loop, review the staged diff, then commit or discard. It works on any codebase. Cost is measured, not claimed (~$0.15 to $0.20 per cycle on claude-sonnet-4-5; Haiku is the V2 cost target).

## How it works

```
┌────────────────────────────────────┐
│  OPERATOR (principal)              │
│  Memory: goal.md, with the grant   │  ← Operator's Intent; authority
│  Reviews the review branch         │
│  Merges or discards                │
└────────────────────────────────────┘
                 │
                 ▼
┌────────────────────────────────────┐
│  PIPELINE (one cycle)              │
│  PRE-FLIGHT → EXAMINE → ACT        │
│    → VERIFY → REFLECT → RECORD     │
│                                    │
│  • PRE-FLIGHT: grant, git, tests   │  ← no model call
│  • EXAMINE: goal, learning, files  │  ← one model call
│  • ACT: apply one change           │  ← one model call
│  • VERIFY: syntax, size, tests     │  ← no model call
│  • REFLECT: prediction vs outcome  │  ← one model call
│  • RECORD: ACM record              │  ← no model call
└────────────────────────────────────┘
                 │
                 ▼
┌────────────────────────────────────┐
│  AGENT EVIDENCE PROXY (AEP)        │
│  localhost:8474                    │
│  Captures every model call         │
│  Writes evidence/*.jsonl           │  ← before the response is released
│  Hash-chained, tamper-evident      │  ← the agent cannot author it
└────────────────────────────────────┘
```

Every cycle is designed to produce two records in the target repo's memory directory when LLM calls traverse the configured proxy (see [Where memory lives](#where-memory-lives)):
- `audit-trail.md` — the agent's reasoning (what it proposed and why)
- `evidence/<ulid>.jsonl` — proxy-captured LLM evidence, independent of the agent's authorship and hash-linked

The ledger can challenge agent self-report for captured calls. It does not cover
traffic that bypasses the proxy or client-side work outside its declared boundary.

## Where memory lives

`.acm/` in the diagram above stands for the repository's memory directory:

- **Bound repository:** when the repository is bound to a scope in a shared memory repository, memory is found there. Memory repositories are listed in the registry `~/.acm/memories` (or the file named by `ACM_MEMORIES_FILE`), one absolute path per line, each containing an `.acm-root` file. A repository is bound when exactly one `<memory>/repositories/<id>/repository.json` lists one of its root commits in `root_commits`. Zero matches means unbound; several matches abort with an error — the scope is never guessed. In bound mode the trail is the optional legacy `audit-trail.md` plus `records/` (one create-only file per cycle), `goal.md` may be preceded by a memory-wide `goal.md`, and no parent directories are searched. ai-steward only writes files into the memory working tree; it never commits to the memory repository.
- **Unbound repository (legacy):** memory is the in-repo `.acm/` folder, exactly as before, and `run-loop` commits it with each review-branch commit.

## Quickstart

**Prerequisites:** Python 3.12+, [agent-evidence-proxy](https://github.com/ntholm86/agent-evidence-proxy) running on `localhost:8474`, `ANTHROPIC_API_KEY` set. Start the proxy with `AEP_ROOT` set to the memory scope's `evidence/` folder (`.acm/evidence` for a legacy repo); the proxy alone decides where evidence is written, ai-steward only sends a session id.

```bash
pip install -e ".[dev]"
```

**In your target repo**, create `.ai-steward.yaml`:

```yaml
models:
  analyze: claude-haiku-4-5
  propose: claude-haiku-4-5
  act: claude-haiku-4-5
  verify: claude-haiku-4-5
  judge: claude-haiku-4-5
```

And `goal.md` in the repository's memory (`.acm/goal.md` for a legacy repo, or the bound scope of the shared memory repository; `ai-steward init` creates it in the right place) — write what you want the codebase to become and why:

````markdown
# Goal — my-project

What this is for and what a good improvement looks like.
The agent reads this before every EXAMINE. Be honest about trade-offs.

## Grant

```ai-steward-grant
revision: 1
allowed: ["src/**", "tests/**"]   # what the steward may change
blocked: []                        # always refused, even if allowed
budget_usd: 5.0                    # total spend allowed per run, in USD
expires: 2026-12-31T23:59:59Z      # after this time the grant grants nothing
safe_state: Stop before the next change; finished work stays on the review branch.
```
````

**The grant is the steward's authority.** You confirm it in the goal; the steward reads it but never writes it. Code checks it before every cycle and again just before any file is written: with no grant, a revoked grant (`revoked: true`), a grant without a safe state, budget or expiry, an expired grant, or an unknown field, no cycle runs and nothing changes. Expiry is checked on every read of the grant, including before each model call, against a clock that never runs backwards within the process. Spending is authority too: before every model call, the grant's `budget_usd` is re-read and the call is refused if its worst-case cost could take spending past it (a change already written in that cycle is rolled back). `budget_usd` in `.ai-steward.yaml` may lower the limit, never raise it, and without a current grant no model call is made. The steward can never change `.acm/**` or `.ai-steward.yaml`, whatever the grant says. `ai-steward init` writes an unconfirmed example (fenced as `yaml`); retag it `ai-steward-grant` to confirm it, and `ai-steward doctor` reports whether a grant is current.

**Run:**

```bash
ai-steward run /path/to/your/repo
```

The loop proposes one change, applies it, verifies tests pass, and stages the diff. You inspect and commit or discard.

## V1 status — ACHIEVED (goal-proposal classification, 2026-06-22)

- Self-targeting proven: ai-steward runs against its own repository; convergence confirmed by consecutive NOTHING FOUND cycles
- Meta-cognitive layer implemented and auto-triggered: LEARN, PROPOSE GOAL, ESCALATE
- Observable Autonomy structural: AEP ledgers co-located with the trail in the repository's memory (`.acm/` or its bound scope)
- Operator's Intent structural: EXAMINE reads the memory's `goal.md` before every proposal
- 295 tests in v0.2.0, mypy-clean, CI on GitHub Actions
- Cost baseline: ~$0.15–0.20/cycle (EXAMINE + ACT + REFLECT, claude-sonnet-4-5)

**V2 (in progress)** — four closing conditions, from the goal proposal PROPOSE GOAL generated: live multi-cycle run with LEARN firing; external repo run post deletion-guard fix; cost-cap enforcement validated live; compounding-error detection across N≥3 cycles.

## Observable Autonomy

The proxy writes each captured session entry **before** releasing the buffered response. Calls routed through it are captured independently of the agent's choice to record them. The trail entry (agent-authored) and JSONL session (proxy-captured) are co-located but distinct — two trust levels, one directory.

```
.acm/                     ← legacy in-repo memory (bound repos: <memory>/repositories/<id>/)
  audit-trail.md          ← agent's claim about what happened (bound: records/<timestamp>-<slug>.md)
  evidence/
    01KV....jsonl         ← independent proof of what the LLM was asked and answered
```

## Development

```bash
pip install -e ".[dev]"
pytest          # 295 tests in v0.2.0
mypy src/       # type-check
```

CI runs both on push via `.github/workflows/ci.yml`.

## Citation

Use [CITATION.cff](./CITATION.cff). The reserved Zenodo deposit for v0.2.0 is
[10.5281/zenodo.24624976](https://doi.org/10.5281/zenodo.24624976) (verify draft status before publishing).

---

Author: [Nils Wendelboe Holmager](https://nilsholmager.com/) · [Project context and connected work](https://nilsholmager.com/research/ai-steward/)

# Changelog

## Unreleased

- Adds the grant: the steward's authority, confirmed by the principal as one
  `ai-steward-grant` block in the goal. No cycle runs without a current grant;
  a revoked grant stops the next cycle; the grant is re-read at the write
  boundary, so a revocation during a cycle is honored before any file changes.
  The steward can never change its own memory or configuration. Each trail
  entry records the grant revision that authorized it. (EAOM LF-05 first proof.)
- Spending is authority too: the grant requires `budget_usd`. Before every
  model call the limit is re-read and the call is refused if its worst-case
  cost could pass it; actual usage is charged after. A refusal after a change
  was written rolls the change back. Config may lower the limit, never raise
  it, and without a current grant no model call is made.
- Authority is time-bounded: the grant requires `expires` (a time with a time
  zone). It is checked on every read of the grant, including before each model
  call and at the write boundary, against a clock that never runs backwards
  within the process.

## v0.1.0 - 2026-11-28

First public release of AI Steward.

- Packages the V1 autonomous improvement pipeline, bound-memory support, goal
  and learning readers, AEP capture integration, staged review workflow, and
  meta-cognitive REORIENT/GRADUATE/ESCALATE phases.
- Adds release-time Python 3.12 compatibility for recursive scope gates.
- Bounds `anthropic` and `httpx` below their incompatible major versions.
- Publishes wheel and source distribution artifacts from tested CI.
- Relates AI Steward to PEA, ACS, ACM, AEP, and the AII publication.

V1 is the released milestone. V2 remains in progress: live multi-cycle
execution, external-repository validation after the deletion guard, live cost
cap validation, and compounding-error detection across N>=3 cycles are not
claimed as complete.

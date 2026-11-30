# Changelog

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

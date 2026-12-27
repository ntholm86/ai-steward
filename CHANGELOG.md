# Changelog

## v0.2.0 - 2026-12-27

- **Execution-boundary, rollback, evidence, and CI hardening (295 tests).**
  `memory.resolve_scope()` fails closed on unreadable registries or degraded
  resolution instead of falling back to legacy `.acm/`; `act.py` enforces
  `load_grant()` + `grant.permits()` and rejects symlinks, untracked files,
  and dirty tracked files before reading contents or calling an LLM; `loop.py`
  closes `aep_session(...)` before recording Silence/Redesign/Stop so AEP
  receipts are preserved, rechecks the grant and `goal_sha256` after VERIFY
  and before staging (rolling back on tamper/revocation), and stages explicit
  `.acm/` trail/evidence/learning/proposal/escalate files; `cli.py` checks the
  grant before creating a review branch and commits meta-cognitive reports so
  multi-cycle loops do not stall; and `release.yml` clones ACM for
  reference-layout conformance tests.

- **Grant expiry uses trusted time.** A grant's expiry was checked against a
  clock that could not run backwards within one process, so a restart with
  the system clock turned back revived an expired grant. Now the time is the
  later of the local clock and an anchor read over HTTPS from the `Date` of
  the model provider the steward already uses (`grant.TIME_SOURCE`), advanced
  by the monotonic clock and read again when the local and monotonic clocks
  disagree (a changed clock, or a sleep some monotonic clocks do not count).
  If that time cannot be read, there is no grant. A fast local clock only
  ends a grant early.

- **One goal-marker reader; the context loaders no longer misread the goal.**
  The loaders that give EXAMINE, LEARN and PROPOSE GOAL the current goal
  found the markers anywhere in the text, so a goal that names the markers
  in its prose (AI Steward's own does) was cut at the wrong place; the grant
  reader already required each marker on a line of its own. Both now use
  `memory.bounded_goal`. Tests run ACM's reference-layout examples
  (`reference-layout/conformance.json`: record fields, goal markers); CI
  clones ACM beside the repository, and the tests fail if it is missing.

- **One copy of each helper; two drift bugs fixed.** Every phase calls the
  model through one helper (`ask`), still on the AEP-captured, spend-guarded
  client; one trail-tail loader and one fenced-block extractor replace three
  copies each. Found on the way: PROPOSE GOAL never saw the current
  `learning.md` (a second assignment overwrote it with the marker surface),
  and the trail and the CLI estimated a cycle's cost with different prices.
  One estimator now prices each phase at its own model, REFLECT included.
  The config keys `input_cost_per_million_tokens` and
  `output_cost_per_million_tokens` are removed and fail with a message; they
  only fed the second estimator, and the init template wrongly said they
  enforced the budget. The EXAMINE waste lens also looks for duplication.

- **Records say the work was autonomous.** Every steward record carries
  `actor-mode: autonomous` (ACM R-16). It shows who did the work; it does not
  change how much the record is trusted, which follows its tier and evidence.

- **Breaking: the evidence proxy is called AEP everywhere.** Following AEP's
  own rename, the client speaks `x-aep-session`; the config key `harness:` is
  now `aep:` (the old key fails, naming the new one); the module
  `ai_steward.harness` is `ai_steward.aep` (`AepConfig`, `aep_session`); and
  trail records list "AEP sessions". Start AEP with `AEP_ROOT` instead of
  `HARNESS_ROOT`. Requires an AEP build with the rename.

- **The account comes before the act.** Before ACT, the steward writes a
  checkpoint record: intent, decision, prediction, risk and file. The final
  record names the checkpoint it completes; a cycle that stops after it (ACT
  failed, VERIFY failed, budget) writes a stop record that cites it and gives
  the reason. A checkpoint with neither means the cycle was interrupted.

- **Fix: in-repo trail records no longer stall `run-loop`.** A silence,
  redesign or stop record left the tracked `.acm` trail modified, so the next
  cycle's clean-tree gate refused to start and two silences could never
  converge. With a review branch active, these records are committed to it.

- **EXAMINE says what it found, and silence must be earned.** EXAMINE now
  returns exactly one outcome: a finding; a bounded silence (the bar used, the
  surfaces read and what was not tested), which is recorded in the trail and
  counts toward convergence; a redesign argument, which is recorded and stops
  the loop for the operator without acting; or a rejection (unusable output, a
  gate refusal, or "nothing" without bounds). Rejections no longer count as
  silence: they join the failure streak, so repeats escalate instead of
  falsely converging. The examine prompt gains "Challenge the first read".

- **LEARN keeps the Learn contract.** It no longer replaces `learning.md`: it
  appends one dated addendum whose heading (date, trigger, and the last trail
  entry read) is written by code. Earlier learning, whether written by people,
  by Agent Cognition Skills' Learn or by earlier runs, is kept byte for byte;
  claims that no longer hold are listed under "Supersedes" rather than deleted.

- **One vocabulary with Agent Cognition Skills.** Phases that do what an ACS
  step does now carry the ACS name: REORIENT is LEARN (and "orientation" is
  "learning"), SCAN is EXAMINE, IMPLEMENT is ACT, and GRADUATE is PROPOSE GOAL
  (writing `goal_proposal.md`; a steward never sets its own goal, it proposes
  one). VERIFY, REFLECT, RECORD and ESCALATE are unchanged. The CLI command
  `reorient` is now `learn`, and config keys follow (`learn_interval`,
  `learn_trail_budget_chars`, `learning_head_budget_chars`,
  `learning_rules_budget_chars`, `max_tokens_examine`, `max_tokens_act`,
  `max_tokens_learn`, `max_tokens_propose_goal`, `models.act`,
  `models.learn`). An old key fails with a message naming the new one, and
  unknown keys are refused instead of silently ignored. The unused
  `vision.md` fallback is removed.
- Adds the grant: the steward's authority, confirmed by the principal as one
  `ai-steward-grant` block in the goal. No cycle runs without a current grant;
  a revoked grant stops the next cycle; the grant is re-read at the write
  boundary in ACT, so a revocation during a cycle is honored before any file changes.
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
- Fixes: a goal that mentions `<!-- goal-history -->` in its text no longer
  hides the grant (markers count only on a line of their own), and memory
  bindings written with a byte-order mark are read instead of ignored.
- Records follow the ACM record standard (SPEC R-16): format, ISO 8601 time
  (no longer `04.34.41`), scope, repository and commit, mandate hash, agent,
  authority (the grant revision), session, every policy and state field
  (`unresolved` when unknown, never omitted), and the AEP ledger files as the
  independent-evidence receipt. AI Steward still depends only on ACM and AEP.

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

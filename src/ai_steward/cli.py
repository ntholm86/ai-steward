"""CLI entry point for ai-steward."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import click
import yaml
from pydantic import ValidationError

from ai_steward.config import AiStewardConfig
from ai_steward.grant import GrantError, load_grant
from ai_steward.aep import BudgetExceeded, aep_session, is_reachable, spend_guard
from ai_steward.memory import (
    MemoryResolutionError,
    MemoryScope,
    resolve_scope,
    trail_exists,
    trail_location,
)
from ai_steward.pipeline import run as pipeline_run
from ai_steward.pipeline._utils import run_verify_command
from ai_steward.pipeline.loop import (
    _commit_proposal,
    _commit_trail,
    _current_branch,
    _is_git_installed,
    _is_git_repo,
    _start_review_branch,
    _switch_back,
)
from ai_steward.pipeline.learn import learn as learn_phase, write_learning
from ai_steward.pipeline.escalate import escalate as escalate_phase, write_report as write_escalate_report
from ai_steward.pipeline.propose_goal import propose_goal as propose_goal_phase, write_proposal as write_goal_proposal


@click.group()
@click.version_option()
def main() -> None:
    """ai-steward: autonomous software evolution."""


def _scope_or_exit(repo_path: Path) -> MemoryScope:
    """Resolve the repo's memory scope; an ambiguous binding aborts the command."""
    try:
        return resolve_scope(repo_path)
    except MemoryResolutionError as exc:
        click.echo(f"Memory resolution failed: {exc}", err=True)
        sys.exit(1)


@main.command()
@click.argument("repo", type=click.Path(exists=True))
def run(repo: str) -> None:
    """Run one evolution cycle against REPO."""
    repo_path = Path(repo).resolve()
    _scope_or_exit(repo_path)
    config_file = repo_path / ".ai-steward.yaml"

    if not config_file.exists():
        click.echo(
            f"No .ai-steward.yaml found in {repo_path}\n"
            "Create one to configure the pipeline. Minimum required:\n\n"
            "  models:\n"
            "    analyze: claude-haiku-4-5\n"
            "    propose: claude-haiku-4-5\n"
            "    act: claude-haiku-4-5\n"
            "    verify: claude-haiku-4-5\n"
            "    judge: claude-haiku-4-5\n",
            err=True,
        )
        sys.exit(1)

    try:
        data = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        data.pop("repo", None)  # repo comes from the CLI arg, not the config file
        config = AiStewardConfig(repo=repo_path, **data)
    except (ValidationError, yaml.YAMLError) as exc:
        click.echo(f"Invalid .ai-steward.yaml: {exc}", err=True)
        sys.exit(1)

    with spend_guard(lambda: _spend_limit(repo_path, config)[0]):
        result = pipeline_run(repo_path, config)

    if result.status == "budget_exhausted":
        click.echo(f"STOPPED: {result.acm_entry}", err=True)
        sys.exit(1)
    elif result.status == "proposed":
        assert result.finding is not None
        f = result.finding
        click.echo(
            f"PROPOSED\n"
            f"  File:   {f.file}\n"
            f"  Change: {f.description}\n"
            f"  Risk:   {f.risk}\n\n"
            f"Staged for review. Inspect with:\n"
            f"  git -C {repo_path} diff --cached"
        )
    elif result.status == "nothing_found":
        click.echo(f"SILENCE (bounded, recorded):\n{result.acm_entry.strip()}")
    elif result.status == "redesign_proposed":
        click.echo(f"REDESIGN ARGUED (recorded; you decide):\n{result.acm_entry.strip()}")
    elif result.status == "examine_rejected":
        click.echo(f"{result.acm_entry}", err=True)
        sys.exit(1)
    elif result.status == "preflight_failed":
        click.echo(f"PREFLIGHT FAILED: {result.preflight_failure}", err=True)
        sys.exit(1)
    elif result.status == "verify_failed":
        click.echo(f"VERIFY FAILED: {result.acm_entry}", err=True)
        sys.exit(1)
    elif result.status == "act_failed":
        click.echo(f"ACT FAILED: {result.acm_entry}", err=True)
        sys.exit(1)


_CONFIG_TEMPLATE = """\
models:
  analyze: claude-haiku-4-5
  propose: claude-haiku-4-5
  act: claude-haiku-4-5
  verify: claude-haiku-4-5
  judge: claude-haiku-4-5
  reflect: claude-haiku-4-5    # optional — defaults to analyze if omitted
  learn: claude-haiku-4-5  # optional — arc-level reading; defaults to analyze

verify_command: python -m pytest --tb=no -q  # or: make test, npm test, etc.

# Scope — which files the agent may read and modify.
# Both lists support glob patterns (e.g. "src/**/*.py", "**/*.ts").
# Empty allowed list means all files are in scope.
# blocked is always applied after allowed.
scope:
  allowed:
    - "src/**/*.py"     # restrict to source files; remove to allow all
  blocked:
    - "tests/**"        # never modify tests
    - ".acm/**"         # never modify the evidence trail

# Token budgets — raise if the model truncates output; lower to reduce cost.
max_tokens_examine: 4096       # EXAMINE: 5-step reasoning needs ~4000; 1024 is too small
max_tokens_act: 4096  # ACT: full file rewrites can be large
max_tokens_reflect: 400     # REFLECT: concise post-cycle reflection
max_tokens_learn: 8192   # LEARN: arc-level reading needs large output
max_tokens_propose_goal: 4096   # PROPOSE GOAL: silence classification + proposal
max_tokens_escalate: 2048   # ESCALATE: focused failure diagnosis (smaller budget)

escalate_streak: 3          # auto-ESCALATE after N consecutive failures (0 disables)

learning_budget_chars: 5000        # chars of generated/trail-markers.md delivered to EXAMINE (tail-first; 500 was ~1 marker)
learning_head_budget_chars: 2000     # chars of learning.md arc-claims head delivered to EXAMINE
learning_rules_budget_chars: 3000    # chars of the "Active operational rules" section delivered to EXAMINE

lenses:
  - mandate       # Operator's Intent check (goal.md)
  - examination   # Code structure and improvement opportunities
  # Example for security audit: add 'security' to focus on attack surface
  # Example for performance: use ['overburden'] to focus on hot paths only

# Safety limits — pipeline stops when either is reached.
max_iterations: 10          # maximum improvement cycles per run
budget_usd: 5.0             # cumulative cost cap in USD
learn_interval: 5        # auto-LEARN every N successful cycles (0 disables)
learn_trail_budget_chars: 50000  # max chars from audit-trail.md for LEARN context

allow_dirty: false          # set true to run on repos with uncommitted changes
review_branch: true         # run-loop: commit proposals to a per-run review branch
                            # (ai-steward/review/<timestamp>) so cycles don't halt on a
                            # dirty tree; review the batch, main stays untouched
acm_scope_depth: 4          # ACM scope traversal depth (org/workspace/team/repo hierarchies)
goal_budget_chars: 3000  # character budget for goal.md excerpts in EXAMINE context

# Input filtering — controls which files enter the EXAMINE context window.
# binary_heuristic_bytes: first N bytes read to detect binary files (NUL-byte heuristic).
# default_skip_dirs: directories excluded when scope.allowed is empty; explicit scope overrides this.
binary_heuristic_bytes: 8192
default_skip_dirs:
  - ".acm"
  - ".git"
  - "__pycache__"
  - ".mypy_cache"
  - ".pytest_cache"
  - "node_modules"
  - ".venv"
  - "venv"
  - ".tox"

sandbox: "docker"           # execution sandbox: "docker" | "local"
"""

_GOAL_TEMPLATE = """\
# Goal — {repo_name}

*Write what you want this codebase to become and why.
The agent reads this before every improvement cycle.*

## What this is for

<!-- Describe the purpose of this codebase in 1-3 sentences. -->

## What a good improvement looks like

<!-- What kinds of changes advance the goal? Name at least one quality bar. -->

## Constraints

<!-- Anything the agent must not touch or trade off against. -->

## Grant

The steward acts only inside this grant, and runs no cycle without it.
To confirm it, edit the fields and change the fence tag from `yaml` to
`ai-steward-grant`. To revoke it, set `revoked: true` or remove the block.

```yaml
revision: 1
allowed: ["src/**", "tests/**"]   # what the steward may change
blocked: []                        # always refused, even if allowed
budget_usd: 5.0                    # total spend allowed per run, in USD
expires: 2026-12-31T23:59:59Z      # after this time the grant grants nothing
safe_state: Stop before the next change; finished work stays on the review branch.
```
"""


@main.command()
@click.argument("repo", type=click.Path(exists=True), default=".")
def doctor(repo: str) -> None:
    """Diagnose setup readiness without running a cycle or changing anything.

    Runs every gate the pipeline enforces (plus the silent ones it does not)
    and reports each with its remediation. Tier-0: no LLM calls, no writes.
    The PRE-FLIGHT checks call the same gate functions the pipeline uses, so
    doctor cannot drift from what a run will actually enforce; a test fails
    CI if a PRE-FLIGHT gate is ever added without a matching check here.
    """
    repo_path = Path(repo).resolve()
    checks: list[tuple[str, bool, str]] = []  # (label, passed, remediation)

    # --- Pipeline gates (same functions as preflight()) ---
    checks.append((
        "git installed",
        _is_git_installed(),
        "install git and ensure it is on PATH",
    ))
    is_repo = _is_git_repo(repo_path)
    checks.append((
        "git repository",
        is_repo,
        "nothing to do — PRE-FLIGHT auto-initializes an empty repo on first run",
    ))

    config: AiStewardConfig | None = None
    config_file = repo_path / ".ai-steward.yaml"
    if not config_file.exists():
        checks.append((
            "config present (.ai-steward.yaml)",
            False,
            f"run: ai-steward init {repo_path}",
        ))
    else:
        try:
            data = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
            data.pop("repo", None)
            config = AiStewardConfig(repo=repo_path, **data)
            checks.append(("config valid", True, ""))
        except (ValidationError, yaml.YAMLError) as exc:
            checks.append(("config valid", False, f"fix .ai-steward.yaml: {exc}"))

    # --- Silent gates: failures the pipeline never reports loudly ---
    scope = _scope_or_exit(repo_path)
    goal = scope.dir / "goal.md"
    goal_label = (
        f"goal written ({goal})" if scope.bound else "goal written (.acm/goal.md)"
    )
    if not goal.exists():
        checks.append((
            goal_label,
            False,
            f"run: ai-steward init {repo_path}, then edit it — it guides every cycle",
        ))
    else:
        text = goal.read_text(encoding="utf-8", errors="ignore")
        template_left = (
            "<!-- Describe the purpose of this codebase in 1-3 sentences. -->" in text
            or "<!-- Describe what a good improvement looks like. -->" in text
        )
        checks.append((
            goal_label,
            not template_left,
            "the goal is still the untouched template — write what you "
            "want the codebase to become; EXAMINE reasons from this text",
        ))

    try:
        grant = load_grant(repo_path)
        checks.append((f"grant current (revision {grant.revision})", True, ""))
    except GrantError as exc:
        checks.append((
            "grant current",
            False,
            f"{exc}; confirm the ai-steward-grant block in the goal — no cycle runs without it",
        ))

    checks.append((
        "ANTHROPIC_API_KEY set",
        bool(os.environ.get("ANTHROPIC_API_KEY")),
        "set ANTHROPIC_API_KEY in the environment before running",
    ))

    if config is not None:
        checks.append((
            f"AEP reachable ({config.aep.endpoint})",
            is_reachable(config.aep),
            "start agent-evidence-proxy, or update aep.endpoint in .ai-steward.yaml",
        ))
        if config.verify_command:
            passed, count = run_verify_command(config.verify_command, repo_path)
            checks.append((
                f"baseline verify green ({count} tests)",
                passed,
                f"fix the failing baseline first: {config.verify_command}",
            ))

    # --- Report (no emoji: PS 5.1 encoding) ---
    failed = 0
    click.echo(f"ai-steward doctor — {repo_path}\n")
    for label, ok, remediation in checks:
        if ok:
            click.echo(f"  [ok]   {label}")
        else:
            failed += 1
            click.echo(f"  [FAIL] {label}\n         -> {remediation}")
    click.echo("")
    if failed:
        click.echo(f"{failed} check(s) failing. Fix and re-run: ai-steward doctor {repo_path}")
        sys.exit(1)
    click.echo(f"All checks pass. Ready: ai-steward run-loop {repo_path}")


@main.command()
@click.argument("repo", type=click.Path(), default=".")
def init(repo: str) -> None:
    """Scaffold .ai-steward.yaml and goal.md in REPO.

    goal.md goes to .acm/ in REPO, or to the repository's scope in the
    shared memory repository when REPO is bound to one.
    """
    repo_path = Path(repo).resolve()
    scope = _scope_or_exit(repo_path)
    config_file = repo_path / ".ai-steward.yaml"
    trail_dir = scope.dir
    goal_file = trail_dir / "goal.md"
    goal_name = str(goal_file) if scope.bound else ".acm/goal.md"

    if config_file.exists():
        click.echo(
            f".ai-steward.yaml already exists in {repo_path}. "
            "Remove it to re-initialize.",
            err=True,
        )
        sys.exit(1)

    config_file.write_text(_CONFIG_TEMPLATE, encoding="utf-8")

    trail_dir.mkdir(parents=True, exist_ok=True)
    goal_created = not goal_file.exists()
    if goal_created:
        goal_file.write_text(
            _GOAL_TEMPLATE.format(repo_name=repo_path.name),
            encoding="utf-8",
        )

    click.echo(f"Initialized ai-steward in {repo_path}")
    click.echo(f"  Created  .ai-steward.yaml      (model configuration)")
    if goal_created:
        click.echo(f"  Created  {goal_name} (edit this — it guides every cycle)")
    else:
        click.echo(f"  Skipped  {goal_name} (already exists)")
    click.echo("")
    click.echo("Next steps:")
    click.echo(f"  1. Edit {goal_name} — describe what you want the codebase to become")
    click.echo("  2. Set ANTHROPIC_API_KEY")
    click.echo("  3. Start agent-evidence-proxy on localhost:8474")
    click.echo(f"  4. Check readiness: ai-steward doctor {repo_path}")
    click.echo(f"  5. Run: ai-steward run {repo_path}")


@main.command()
@click.argument("repo", type=click.Path(exists=True))
def learn(repo: str) -> None:
    """Read the whole trail and append a LEARN addendum to learning.md.

    LEARN reads the full audit trail, forms arc-claims about the target,
    and appends them to learning.md in the repository's memory (.acm/ or its bound
    scope). This gives the pipeline fresh learning
    for subsequent EXAMINE calls.

    Triggers automatically during multi-cycle runs after N successful cycles,
    after NOTHING FOUND, or after VERIFY FAILED. This command runs it manually.
    """
    repo_path = Path(repo).resolve()
    config_file = repo_path / ".ai-steward.yaml"

    if not config_file.exists():
        click.echo(
            f"No .ai-steward.yaml found in {repo_path}\n"
            "Run 'ai-steward init' first.",
            err=True,
        )
        sys.exit(1)

    try:
        data = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        data.pop("repo", None)
        config = AiStewardConfig(repo=repo_path, **data)
    except (ValidationError, yaml.YAMLError) as exc:
        click.echo(f"Invalid .ai-steward.yaml: {exc}", err=True)
        sys.exit(1)

    # Check if the audit trail exists
    _scope_or_exit(repo_path)
    if not trail_exists(repo_path):
        click.echo(
            f"No audit trail found in {repo_path} (checked {trail_location(repo_path)})\n"
            "Run at least one improvement cycle first.",
            err=True,
        )
        sys.exit(1)

    click.echo(f"LEARN: Reading trail and forming arc-claims...")
    try:
        with spend_guard(lambda: _spend_limit(repo_path, config)[0]), \
                aep_session(repo_path, config.aep):
            content, in_tok, out_tok = learn_phase(repo_path, config, trigger="manual")
    except BudgetExceeded as exc:
        click.echo(f"STOPPED: {exc}", err=True)
        sys.exit(1)
    learning_path = write_learning(repo_path, content, trigger="manual")

    click.echo(f"LEARN complete")
    click.echo(f"  Tokens:  {in_tok} in / {out_tok} out")
    click.echo(f"  Wrote:   {learning_path}")
    click.echo("")
    click.echo("The next EXAMINE will read this fresh learning.")


def _spend_limit(repo: Path, config: AiStewardConfig) -> tuple[float | None, str]:
    """The spend limit: the grant's budget, narrowed by config.

    Re-read before every model call, so a narrowed or revoked grant applies to
    the very next call. Config may lower the limit, never raise it.
    """
    try:
        granted = load_grant(repo).budget_usd
    except GrantError:
        return None, "no current grant"  # spending is authority: no grant, no spend
    configured = config.budget_usd if config.budget_usd > 0 else None
    if configured is not None and configured < granted:
        return configured, "config"
    return granted, f"grant budget ${granted:.2f}"


@main.command("run-loop")
@click.argument("repo", type=click.Path(exists=True))
def run_loop(repo: str) -> None:
    """Run the loop until convergence (Convergence Is Silence).

    Iterates improvement cycles up to max_iterations. Triggers LEARN
    every learn_interval successful cycles. Stops cleanly on two
    consecutive NOTHING FOUND (convergence signal).
    """
    repo_path = Path(repo).resolve()
    _scope_or_exit(repo_path)
    config_file = repo_path / ".ai-steward.yaml"

    if not config_file.exists():
        click.echo(
            f"No .ai-steward.yaml found in {repo_path}\n"
            "Run 'ai-steward init' first.",
            err=True,
        )
        sys.exit(1)

    try:
        data = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        data.pop("repo", None)
        config = AiStewardConfig(repo=repo_path, **data)
    except (ValidationError, yaml.YAMLError) as exc:
        click.echo(f"Invalid .ai-steward.yaml: {exc}", err=True)
        sys.exit(1)

    nothing_found_streak = 0
    failure_streak = 0
    successful_cycles = 0

    # Review-branch batching: proposals commit to a per-run branch so the tree
    # returns to clean and the next cycle can start. The operator reviews the
    # batch (one branch diff against base) and merges or discards; main is
    # never touched by the loop. Skipped (old halting behavior kept) when the
    # operator opted into allow_dirty, disabled review_branch, the tree already
    # has pending work, HEAD is detached, or branch creation fails.
    base_branch: str | None = None
    review_branch: str | None = None
    if config.review_branch and not config.allow_dirty and _is_git_repo(repo_path):
        # Check the grant BEFORE mutating git state (creating a review branch).
        from ai_steward.grant import GrantError, load_grant
        try:
            load_grant(repo_path)
        except GrantError as exc:
            click.echo(f"PREFLIGHT FAILED: no current grant: {exc}", err=True)
            sys.exit(1)
        base_branch = _current_branch(repo_path)
        if base_branch is not None:
            review_branch = _start_review_branch(repo_path, base_branch)
            if review_branch is not None:
                click.echo(
                    f"Review branch: {review_branch}\n"
                    f"  Proposals commit there per cycle; {base_branch} stays untouched.\n"
                    f"  Review when done: git -C {repo_path} diff {base_branch}...{review_branch}"
                )
            else:
                click.echo(
                    "Note: could not create a review branch -- running without "
                    "batching; the loop halts when a proposal is pending.",
                    err=True,
                )
    if review_branch is None and not config.allow_dirty:
        click.echo(
            "Note: allow_dirty is false and no review branch is active — each PROPOSED\n"
            "      cycle stages changes in git, and PRE-FLIGHT's clean-tree gate will\n"
            "      halt the loop while a change is pending. Commit or discard staged\n"
            "      changes to continue, or set allow_dirty: true to skip this gate."
        )

    def _finish() -> None:
        """Return to the base branch; print the review summary once."""
        if review_branch is None or base_branch is None:
            return
        if _switch_back(repo_path, base_branch):
            click.echo(
                f"\nReview batch: git -C {repo_path} diff {base_branch}...{review_branch}\n"
                f"  Merge to accept, or delete the branch to discard."
            )
        else:
            click.echo(
                f"Warning: could not switch back to {base_branch}; "
                f"still on {review_branch}.",
                err=True,
            )

    with spend_guard(lambda: _spend_limit(repo_path, config)[0]) as guard:
        try:
            for cycle in range(1, config.max_iterations + 1):
                click.echo(f"\nCycle {cycle}/{config.max_iterations}")
                result = pipeline_run(repo_path, config)

                if review_branch is not None and result.status in (
                    "nothing_found", "redesign_proposed", "act_failed", "verify_failed", "budget_exhausted"
                ):
                    # Keep the tree clean for the next cycle: the record joins the review batch.
                    _commit_trail(repo_path, cycle, result.status)
                if result.status == "budget_exhausted":
                    raise BudgetExceeded(result.acm_entry)
                if result.status == "preflight_failed":
                    click.echo(f"PREFLIGHT FAILED: {result.preflight_failure}", err=True)
                    _finish()
                    sys.exit(1)
                elif result.status == "proposed":
                    assert result.finding is not None
                    nothing_found_streak = 0
                    failure_streak = 0
                    successful_cycles += 1
                    if review_branch is not None:
                        if _commit_proposal(repo_path, result.finding, cycle):
                            click.echo(
                                f"  PROPOSED: {result.finding.description}\n"
                                f"  Committed to {review_branch} (cycle {cycle})."
                            )
                        else:
                            click.echo(
                                f"  PROPOSED: {result.finding.description}\n"
                                "  WARNING: review-branch commit failed; change left staged.",
                                err=True,
                            )
                    else:
                        click.echo(
                            f"  PROPOSED: {result.finding.description}\n"
                            f"  Staged for review."
                        )
                    # LEARN trigger — fires when Nth successful cycle completes
                    if (
                        config.learn_interval > 0
                        and successful_cycles % config.learn_interval == 0
                    ):
                        if trail_exists(repo_path):
                            click.echo(
                                f"\nLEARN: {successful_cycles} successful cycles"
                                " — re-reading trail..."
                            )
                            with aep_session(repo_path, config.aep):
                                content, in_tok, out_tok = learn_phase(
                                    repo_path, config, trigger="auto"
                                )
                            write_learning(repo_path, content, trigger="auto")
                            if review_branch is not None:
                                _commit_trail(repo_path, cycle, "learn")
                            click.echo(f"LEARN complete ({in_tok} in / {out_tok} out)")
                elif result.status == "nothing_found":
                    nothing_found_streak += 1
                    failure_streak = 0
                    click.echo(f"  SILENCE, bounded (streak: {nothing_found_streak})")
                    if nothing_found_streak >= 2:
                        click.echo(
                            "\nConvergence: 2 consecutive bounded silences."
                        )
                        # PROPOSE GOAL phase — classify the silence and propose next goal
                        if trail_exists(repo_path):
                            click.echo("PROPOSE GOAL: classifying silence — reading goal and trail...")
                            with aep_session(repo_path, config.aep):
                                proposal, g_in_tok, g_out_tok = propose_goal_phase(
                                    repo_path, config, trigger=f"nothing_found_streak_{nothing_found_streak}"
                                )
                            proposal_path = write_goal_proposal(repo_path, proposal)
                            if review_branch is not None:
                                _commit_trail(repo_path, cycle, "propose_goal")
                            click.echo(
                                f"PROPOSE GOAL complete ({g_in_tok} in / {g_out_tok} out)\n"
                                f"  Proposal: {proposal_path}\n"
                                f"  Review the proposal and decide: update goal, change scope, or continue."
                            )
                        else:
                            click.echo("Loop complete.")
                        _finish()
                        return
                elif result.status == "redesign_proposed":
                    click.echo(
                        "\nREDESIGN ARGUED: EXAMINE says the structure is wrong and patching will not help.\n"
                        "  Recorded in the trail; the loop stops so you can decide."
                    )
                    _finish()
                    return
                elif result.status in ("verify_failed", "act_failed", "examine_rejected"):
                    nothing_found_streak = 0
                    failure_streak += 1
                    click.echo(f"  {result.status.upper()}: {result.acm_entry} (failure streak: {failure_streak})")
                    if config.escalate_streak > 0 and failure_streak >= config.escalate_streak:
                        if trail_exists(repo_path):
                            click.echo(
                                f"\nESCALATE: {failure_streak} consecutive failures"
                                " — classifying failure pattern..."
                            )
                            with aep_session(repo_path, config.aep):
                                report, e_in_tok, e_out_tok = escalate_phase(
                                    repo_path, config,
                                    trigger=f"failure_streak_{failure_streak}",
                                    current_error=result.acm_entry,
                                )
                            report_path = write_escalate_report(repo_path, report)
                            if review_branch is not None:
                                _commit_trail(repo_path, cycle, "escalate")
                            click.echo(
                                f"ESCALATE complete ({e_in_tok} in / {e_out_tok} out)\n"
                                f"  Report: {report_path}\n"
                                f"  Review the report and decide: fix tooling, adjust config, or update goal."
                            )
                        else:
                            click.echo("Escalation limit reached. Check errors above.")
                        _finish()
                        return
        except BudgetExceeded as exc:
            click.echo(f"\nBudget limit reached: {exc}. Stopping. Total cost: ${guard.spent:.4f}.")
            _finish()
            return

    click.echo(f"\nMax iterations ({config.max_iterations}) reached."
               f" Total cost: ${guard.spent:.4f}.")
    _finish()

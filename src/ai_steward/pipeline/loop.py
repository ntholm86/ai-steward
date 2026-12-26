"""V1 pipeline orchestrator for ai-steward.

One cycle: PRE-FLIGHT → EXAMINE → (checkpoint) → ACT → VERIFY → REFLECT → RECORD
Stops before release: the staged change waits for operator review.

Full phase specification, gate conditions, and data types are in:
  .acm/audit-trail.md  (entry: 2026-06-19 — V1 pipeline design; in the shared memory
  repository when this repo is bound)
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Literal

from ai_steward.config import AiStewardConfig
from ai_steward.grant import GrantError, load_grant
from ai_steward.aep import BudgetExceeded, aep_session, is_reachable
from ai_steward.memory import resolve_scope
from ai_steward.pipeline._types import Finding, LoopResult, Redesign, Rejected, Silence
from ai_steward.pipeline._utils import run_verify_command
from ai_steward.pipeline.act import act
from ai_steward.pipeline.record import (
    estimate_cycle_cost,
    record,
    record_checkpoint,
    record_examination,
    record_stop,
)
from ai_steward.pipeline.reflect import reflect
from ai_steward.pipeline.examine import examine
from ai_steward.pipeline.verify import verify
from ai_steward.rollback import rollback_file

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers (tier-0, no LLM calls)
# ---------------------------------------------------------------------------


def _is_git_installed() -> bool:
    """Check if git is available on the system."""
    result = subprocess.run(
        ["git", "--version"],
        capture_output=True,
    )
    return result.returncode == 0


def _is_git_repo(repo: Path) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--git-dir"],
        cwd=repo,
        capture_output=True,
    )
    return result.returncode == 0


def _git_auto_init(repo: Path) -> bool:
    """Initialise a git repo with an initial commit.

    Used by PRE-FLIGHT when the target directory has no git history.
    Sets a minimal git identity so the commit succeeds in any environment.
    Returns True if all steps succeeded, False if git is unavailable.
    """
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "ai-steward",
        "GIT_AUTHOR_EMAIL": "ai-steward@local",
        "GIT_COMMITTER_NAME": "ai-steward",
        "GIT_COMMITTER_EMAIL": "ai-steward@local",
    }
    for cmd in [
        ["git", "init"],
        ["git", "add", "-A"],
        ["git", "commit", "--allow-empty", "-m", "initial commit (provisioned by ai-steward)"],
    ]:
        result = subprocess.run(cmd, cwd=repo, capture_output=True, env=env)
        if result.returncode != 0:
            return False
    return True


def _is_git_clean(repo: Path) -> bool:
    result = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == ""


# ---------------------------------------------------------------------------
# Review-branch batching (tier-0)
#
# The loop's autonomy model: proposals are committed to a per-run review
# branch so the tree returns to clean and the next cycle can start. The
# operator reviews the whole batch (one branch diff) and merges or discards.
# main is never touched by the loop itself. This replaces the old behavior
# where a staged proposal left the tree dirty and PRE-FLIGHT halted the loop
# after a single cycle.
# ---------------------------------------------------------------------------

_REVIEW_AUTHOR_ENV = {
    "GIT_AUTHOR_NAME": "ai-steward",
    "GIT_AUTHOR_EMAIL": "ai-steward@local",
    "GIT_COMMITTER_NAME": "ai-steward",
    "GIT_COMMITTER_EMAIL": "ai-steward@local",
}


def _current_branch(repo: Path) -> str | None:
    """Current branch name, or None when HEAD is detached."""
    result = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _start_review_branch(repo: Path, base_branch: str) -> str | None:
    """Create and switch to a fresh review branch off the current HEAD.

    Branch name is unique per run: ai-steward/review/YYYYMMDD-HHMMSS.
    Returns the branch name, or None if creation/switch failed (callers
    must treat None as: continue on the base branch, old behavior).
    """
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    branch = f"ai-steward/review/{stamp}"
    result = subprocess.run(
        ["git", "switch", "-c", branch],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    return branch


def _commit_proposal(repo: Path, finding: "Finding", cycle: int) -> bool:
    """Stage and commit the pending proposal on the current branch.

    Commits the proposal's target file plus, for a repo that is not bound to
    a shared memory, the in-repo .acm trail artifacts the cycle produced, so
    branch diff = complete record of the loop's work. For a bound repo the
    trail lives in the memory repository, which is never touched here: its
    files stay uncommitted in the memory working tree.
    The commit message links the finding to its trail evidence.
    Returns True on success.
    """
    env = {**os.environ, **_REVIEW_AUTHOR_ENV}
    scope = resolve_scope(repo)
    # Stage the proposal's target file; stage .acm artifacts only when present
    # (a repo without .acm must not fail the add — git errors on missing paths).
    add = subprocess.run(
        ["git", "add", "--", finding.file],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if add.returncode != 0:
        return False
    if not scope.bound and (repo / ".acm").is_dir():
        for rel in (".acm/audit-trail.md", ".acm/evidence"):
            if (repo / rel).exists():
                subprocess.run(
                    ["git", "add", "--", rel],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                )
    if scope.bound:
        evidence = (
            f"Evidence: {scope.dir} in the shared memory repository "
            "(uncommitted there; records/ entry + evidence/, hash-chained AEP capture)."
        )
    else:
        evidence = (
            "Evidence: .acm/audit-trail.md (this commit) + .acm/evidence/ "
            "(hash-chained AEP capture)."
        )
    message = (
        f"ai-steward cycle {cycle}: {finding.description}\n\n"
        f"File: {finding.file}\n"
        f"Risk: {finding.risk}\n"
        f"Prediction: {finding.prediction}\n\n"
        f"{evidence}"
    )
    commit = subprocess.run(
        ["git", "commit", "-m", message],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
    )
    return commit.returncode == 0


def _commit_trail(repo: Path, cycle: int, status: str) -> bool:
    """Commit the in-repo trail a cycle wrote without proposing a change.

    A silence, redesign or stop record otherwise leaves the trail modified and the
    next cycle's clean-tree gate refuses to start. A bound repo's trail lives in
    the memory repository, so there is nothing to commit here.
    Returns True when a commit was made.
    """
    if resolve_scope(repo).bound or not (repo / ".acm").is_dir():
        return False
    for rel in (
        ".acm/audit-trail.md",
        ".acm/evidence",
        ".acm/learning.md",
        ".acm/goal_proposal.md",
        ".acm/escalate_report.md",
    ):
        if (repo / rel).exists():
            subprocess.run(["git", "add", "--", rel], cwd=repo, capture_output=True, text=True)
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo, capture_output=True)
    if staged.returncode == 0:
        return False
    commit = subprocess.run(
        ["git", "commit", "-m", f"ai-steward cycle {cycle}: {status} recorded\n\nEvidence: .acm/audit-trail.md"],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **_REVIEW_AUTHOR_ENV},
    )
    return commit.returncode == 0


def _switch_back(repo: Path, branch: str) -> bool:
    """Return to the base branch, leaving review commits on the review branch."""
    result = subprocess.run(
        ["git", "switch", branch],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0







def _get_diff(repo: Path, rel_path: str) -> str:
    """Capture unstaged diff of a file vs HEAD."""
    result = subprocess.run(
        ["git", "diff", "HEAD", "--", rel_path],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    return result.stdout


# ---------------------------------------------------------------------------
# PRE-FLIGHT (tier 0 — all gates must pass before first LLM call)
# ---------------------------------------------------------------------------


def preflight(repo: Path, config: AiStewardConfig) -> tuple[bool, str, int]:
    """Run all tier-0 gates.

    Returns (passed, failure_reason, baseline_test_count).
    baseline_test_count is 0 when any gate fails before the test run.
    """
    if not _is_git_installed():
        return False, "git is not installed — install git to proceed", 0

    if not repo.exists():
        return False, f"repo path does not exist: {repo}", 0

    if not _is_git_repo(repo):
        if not _git_auto_init(repo):
            return False, "not a git repository and git init failed — is git installed?", 0

    if not _is_git_clean(repo) and not config.allow_dirty:
        return False, "working tree has uncommitted changes", 0

    if not is_reachable(config.aep):
        return False, f"AEP unreachable at {config.aep.endpoint}", 0

    passed, count = run_verify_command(config.verify_command, repo)
    if not passed:
        return False, "baseline verify command failed — repo must be green before evolution", 0

    return True, "", count


# ---------------------------------------------------------------------------
# Pipeline entry point
# ---------------------------------------------------------------------------


def run(repo: Path, config: AiStewardConfig) -> LoopResult:
    """Run one V1 pipeline cycle.

    PRE-FLIGHT → EXAMINE → (checkpoint) → ACT → VERIFY → REFLECT → RECORD
    Stops before release: the staged change waits for operator review.
    No cycle runs without a current grant from the principal's goal; the
    refusal happens before any LLM call and changes nothing.
    """
    try:
        grant = load_grant(repo)
    except GrantError as exc:
        reason = f"no current grant: {exc}"
        return LoopResult(
            status="preflight_failed",
            finding=None,
            diff=None,
            acm_entry=f"PRE-FLIGHT FAILED: {reason}",
            preflight_failure=reason,
        )

    passed, reason, baseline_count = preflight(repo, config)
    if not passed:
        return LoopResult(
            status="preflight_failed",
            finding=None,
            diff=None,
            acm_entry=f"PRE-FLIGHT FAILED: {reason}",
            preflight_failure=reason,
        )

    # A model call refused for budget stops the cycle; a change already written
    # is rolled back, so the safe state holds no half-finished work.
    written: Path | None = None
    finding: Finding | None = None
    non_finding_outcome: Silence | Redesign | None = None
    rejected_outcome: Rejected | None = None
    stop_info: tuple[Literal["act_failed", "verify_failed"], str, str | None] | None = None
    diff: str = ""
    aep_ctx: dict[str, list[str]] | None = None
    try:
        with aep_session(repo, config.aep) as aep_ctx:
            outcome = examine(repo, config)
            if isinstance(outcome, Rejected):
                rejected_outcome = outcome
            elif not isinstance(outcome, Finding):
                non_finding_outcome = outcome
            else:
                finding = outcome
                finding.grant_revision = grant.revision
                finding.checkpoint = record_checkpoint(repo, finding)

                ok, reason, original_size, act_in_tok, act_out_tok = act(repo, config, finding)
                finding.act_input_tokens = act_in_tok
                finding.act_output_tokens = act_out_tok
                if not ok:
                    stop_info = ("act_failed", reason, None)
                else:
                    diff = _get_diff(repo, finding.file)
                    changed_file = repo / finding.file
                    written = changed_file
                    ok, reason = verify(repo, config, changed_file, original_size, baseline_count)
                    if not ok:
                        stop_info = ("verify_failed", reason, diff)
                    else:
                        # Post-VERIFY authority boundary: ensure neither the verify command
                        # nor an external revocation altered goal.md or withdrew the grant.
                        try:
                            post_grant = load_grant(repo)
                            if grant.goal_sha256 and post_grant.goal_sha256 != grant.goal_sha256:
                                raise GrantError("goal.md changed during cycle; refusing to stage")
                            if not post_grant.permits(repo, finding.file):
                                raise GrantError(
                                    f"grant revision {post_grant.revision} no longer permits {finding.file}"
                                )
                        except GrantError as exc:
                            rollback_file(repo, changed_file)
                            written = None
                            stop_info = ("verify_failed", f"refused after VERIFY: {exc}", diff)
                        else:
                            # REFLECT is an LLM call — inside the AEP session so its session
                            # is captured alongside EXAMINE and ACT.
                            reflection, refl_in_tok, refl_out_tok = reflect(repo, config, finding, diff)
                            finding.reflection = reflection
                            finding.reflect_input_tokens = refl_in_tok
                            finding.reflect_output_tokens = refl_out_tok
    except BudgetExceeded as exc:
        aep_session_paths = (
            aep_ctx.get("session_paths", []) if isinstance(aep_ctx, dict) else []
        )
        if written is not None:
            rollback_file(repo, written)
        if finding is not None and finding.checkpoint:
            record_stop(repo, finding, "budget_exhausted", str(exc), aep_session_paths=aep_session_paths)
        return LoopResult(
            status="budget_exhausted",
            finding=None,
            diff=None,
            acm_entry=f"BUDGET: {exc}",
            aep_session_paths=aep_session_paths,
        )

    # session_paths populated in aep_session's finally block — contains
    # all .jsonl files created during this run (EXAMINE + ACT + REFLECT).
    # aep_ctx is None when the session is mocked (tests) — handled gracefully.
    aep_session_paths = (
        aep_ctx.get("session_paths", []) if isinstance(aep_ctx, dict) else []
    )

    if rejected_outcome is not None:
        return LoopResult(
            status="examine_rejected",
            finding=None,
            diff=None,
            acm_entry=f"EXAMINE REJECTED: {rejected_outcome.reason}",
            aep_session_paths=aep_session_paths,
        )
    if non_finding_outcome is not None:
        entry = record_examination(repo, non_finding_outcome, grant.revision, aep_session_paths=aep_session_paths)
        return LoopResult(
            status="nothing_found" if isinstance(non_finding_outcome, Silence) else "redesign_proposed",
            finding=None,
            diff=None,
            acm_entry=entry,
            aep_session_paths=aep_session_paths,
        )
    if stop_info is not None:
        assert finding is not None
        stop_status, stop_reason, stop_diff = stop_info
        record_stop(repo, finding, stop_status, stop_reason, aep_session_paths=aep_session_paths)
        prefix = "ACT FAILED" if stop_status == "act_failed" else "VERIFY FAILED"
        return LoopResult(
            status=stop_status,
            finding=finding,
            diff=stop_diff,
            acm_entry=f"{prefix}: {stop_reason}",
            aep_session_paths=aep_session_paths,
            cycle_cost_usd=estimate_cycle_cost(config, finding),
        )

    assert finding is not None
    # Final pre-staging authority check: catch any revocation or goal.md edit
    # that arrived during REFLECT before recording or staging the proposal.
    try:
        stage_grant = load_grant(repo)
        if grant.goal_sha256 and stage_grant.goal_sha256 != grant.goal_sha256:
            raise GrantError("goal.md changed before staging; refusing to stage")
        if not stage_grant.permits(repo, finding.file):
            raise GrantError(f"grant revision {stage_grant.revision} no longer permits {finding.file}")
    except GrantError as exc:
        if written is not None:
            rollback_file(repo, written)
        record_stop(repo, finding, "verify_failed", f"refused before staging: {exc}", aep_session_paths=aep_session_paths)
        return LoopResult(
            status="verify_failed",
            finding=finding,
            diff=diff,
            acm_entry=f"VERIFY FAILED: refused before staging: {exc}",
            aep_session_paths=aep_session_paths,
            cycle_cost_usd=estimate_cycle_cost(config, finding),
        )

    acm_entry = record(repo, config, finding, diff, aep_session_paths=aep_session_paths)

    return LoopResult(
        status="proposed",
        finding=finding,
        diff=diff,
        acm_entry=acm_entry,
        aep_session_paths=aep_session_paths,
        cycle_cost_usd=estimate_cycle_cost(config, finding),
    )
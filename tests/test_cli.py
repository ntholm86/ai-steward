"""Tests for the ai-steward CLI."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ai_steward.cli import main
from ai_steward.pipeline._types import Finding, LoopResult


def test_init_creates_config_and_goal(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["init", str(tmp_path)])

    assert result.exit_code == 0, result.output
    config = tmp_path / ".ai-steward.yaml"
    goal = tmp_path / ".acm" / "goal.md"
    assert config.exists()
    assert goal.exists()
    assert "claude-haiku-4-5" in config.read_text()
    assert tmp_path.name in goal.read_text()
    assert "Next steps:" in result.output


def test_init_config_includes_full_tuning_surface(tmp_path: Path) -> None:
    """Generated config must expose all operator-tunable parameters.

    New adopters discover what can be configured from the generated file.
    Parameters added after the initial template (max_tokens_*, budget_usd,
    max_iterations, allow_dirty) must appear so operators don't need to
    read source code to know they exist.
    """
    runner = CliRunner()
    runner.invoke(main, ["init", str(tmp_path)])

    config_text = (tmp_path / ".ai-steward.yaml").read_text()
    for field in ("max_tokens_examine", "max_tokens_act", "max_tokens_reflect",
                  "max_iterations", "budget_usd", "allow_dirty", "scope",
                  "binary_heuristic_bytes", "default_skip_dirs",
                  "learning_head_budget_chars", "learning_rules_budget_chars"):
        assert field in config_text, f"'{field}' missing from init config template"


def test_init_aborts_if_config_already_exists(tmp_path: Path) -> None:
    (tmp_path / ".ai-steward.yaml").write_text("existing", encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(main, ["init", str(tmp_path)])

    assert result.exit_code == 1
    assert "already exists" in result.output


def test_init_skips_goal_if_already_exists(tmp_path: Path) -> None:
    trail_dir = tmp_path / ".acm"
    trail_dir.mkdir()
    existing = "# My existing goal\n"
    (trail_dir / "goal.md").write_text(existing, encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(main, ["init", str(tmp_path)])

    assert result.exit_code == 0
    assert "Skipped  .acm/goal.md" in result.output
    assert (trail_dir / "goal.md").read_text() == existing


# ---------------------------------------------------------------------------
# run-loop tests
# ---------------------------------------------------------------------------

_MINIMAL_CONFIG = """\
models:
  analyze: claude-haiku-4-5
  propose: claude-haiku-4-5
  act: claude-haiku-4-5
  verify: claude-haiku-4-5
  judge: claude-haiku-4-5
max_iterations: 10
learn_interval: 0
"""


def _make_finding() -> Finding:
    return Finding(
        file="src/foo.py",
        description="Add missing type annotation",
        proposed_change="def foo(x: int) -> None:",
        rationale="Improves type safety",
        risk="low",
        prediction="Tests pass",
        examination_summary="Found unannotated parameter",
    )


def test_run_loop_converges_on_nothing_found(tmp_path: Path) -> None:
    """Two consecutive NOTHING FOUND stops the loop cleanly."""
    (tmp_path / ".ai-steward.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")
    nothing_found = LoopResult(
        status="nothing_found", finding=None, diff=None, acm_entry="EXAMINE: no finding"
    )
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=nothing_found), \
         patch("ai_steward.cli.propose_goal_phase", return_value=("proposal", 10, 5)), \
         patch("ai_steward.cli.write_goal_proposal", return_value=tmp_path / ".acm" / "goal_proposal.md"):
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Convergence" in result.output
    assert "bounded silences" in result.output


def test_run_loop_respects_max_iterations(tmp_path: Path) -> None:
    """Loop stops when max_iterations is reached without convergence."""
    config_text = _MINIMAL_CONFIG.replace("max_iterations: 10", "max_iterations: 3")
    (tmp_path / ".ai-steward.yaml").write_text(config_text, encoding="utf-8")
    proposed = LoopResult(
        status="proposed",
        finding=_make_finding(),
        diff="--- a\n+++ b\n",
        acm_entry="entry",
    )
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=proposed) as mock_run:
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert mock_run.call_count == 3
    assert "Max iterations (3)" in result.output


def test_run_loop_exits_on_preflight_failed(tmp_path: Path) -> None:
    """Preflight failure causes exit code 1."""
    (tmp_path / ".ai-steward.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")
    failed = LoopResult(
        status="preflight_failed",
        finding=None,
        diff=None,
        acm_entry="",
        preflight_failure="git is not installed",
    )
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=failed):
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 1
    assert "PREFLIGHT FAILED" in result.output


def test_run_loop_triggers_learn_at_interval(tmp_path: Path) -> None:
    """LEARN fires after learn_interval successful cycles."""
    config_text = _MINIMAL_CONFIG.replace("learn_interval: 0", "learn_interval: 2")
    (tmp_path / ".ai-steward.yaml").write_text(config_text, encoding="utf-8")
    # Create audit-trail.md so the learn trigger fires
    acm_dir = tmp_path / ".acm"
    acm_dir.mkdir()
    (acm_dir / "audit-trail.md").write_text("# Trail\n", encoding="utf-8")

    proposed = LoopResult(
        status="proposed",
        finding=_make_finding(),
        diff="--- a\n+++ b\n",
        acm_entry="entry",
    )
    nothing_found = LoopResult(
        status="nothing_found", finding=None, diff=None, acm_entry=""
    )
    # 2 proposed → LEARN fires → 2 nothing_found → convergence → PROPOSE GOAL fires
    side_effects = [proposed, proposed, nothing_found, nothing_found]
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", side_effect=side_effects), \
         patch("ai_steward.cli.learn_phase", return_value=("arc claims", 100, 50)) as mock_learn, \
         patch("ai_steward.cli.write_learning", return_value=acm_dir / "learning.md"), \
         patch("ai_steward.cli.propose_goal_phase", return_value=("proposal", 200, 80)), \
         patch("ai_steward.cli.write_goal_proposal", return_value=acm_dir / "goal_proposal.md"):
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert mock_learn.call_count == 1
    assert "LEARN" in result.output


def test_run_loop_escalates_on_failure_streak(tmp_path: Path) -> None:
    """Three consecutive failures trigger ESCALATE and stop the loop."""
    config_text = _MINIMAL_CONFIG + "escalate_streak: 3\n"
    (tmp_path / ".ai-steward.yaml").write_text(config_text, encoding="utf-8")
    acm_dir = tmp_path / ".acm"
    acm_dir.mkdir()
    (acm_dir / "audit-trail.md").write_text("# Trail\n", encoding="utf-8")

    verify_failed = LoopResult(
        status="verify_failed",
        finding=_make_finding(),
        diff="--- a\n+++ b\n",
        acm_entry="VERIFY FAILED: 3 test errors",
    )
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=verify_failed), \
         patch("ai_steward.cli.escalate_phase", return_value=("report", 100, 40)) as mock_escalate, \
         patch("ai_steward.cli.write_escalate_report", return_value=acm_dir / "escalate_report.md"):
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert mock_escalate.call_count == 1
    assert "ESCALATE" in result.output


def test_run_loop_shows_allow_dirty_warning_when_false(tmp_path: Path) -> None:
    """Startup warning appears when allow_dirty is false (the default)."""
    (tmp_path / ".ai-steward.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")
    nothing_found = LoopResult(
        status="nothing_found", finding=None, diff=None, acm_entry=""
    )
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=nothing_found), \
         patch("ai_steward.cli.propose_goal_phase", return_value=("proposal", 10, 5)), \
         patch("ai_steward.cli.write_goal_proposal", return_value=tmp_path / ".acm" / "goal_proposal.md"):
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "allow_dirty" in result.output


def test_run_loop_no_allow_dirty_warning_when_true(tmp_path: Path) -> None:
    """No startup warning when allow_dirty is explicitly true."""
    config_text = _MINIMAL_CONFIG + "allow_dirty: true\n"
    (tmp_path / ".ai-steward.yaml").write_text(config_text, encoding="utf-8")
    nothing_found = LoopResult(
        status="nothing_found", finding=None, diff=None, acm_entry=""
    )
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=nothing_found), \
         patch("ai_steward.cli.propose_goal_phase", return_value=("proposal", 10, 5)), \
         patch("ai_steward.cli.write_goal_proposal", return_value=tmp_path / ".acm" / "goal_proposal.md"):
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "allow_dirty" not in result.output


def test_run_loop_stops_when_a_call_is_refused_for_budget(tmp_path: Path) -> None:
    """A model call refused for budget ends the run cleanly."""
    (tmp_path / ".ai-steward.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")
    refused = LoopResult(status="budget_exhausted", finding=None, diff=None, acm_entry="BUDGET: limit reached")
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=refused) as mock_run:
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Budget limit reached" in result.output
    assert mock_run.call_count == 1


def test_rejected_examinations_escalate_instead_of_converging(tmp_path: Path) -> None:
    """Unusable EXAMINE output is a failure, never convergence."""
    (tmp_path / ".ai-steward.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")
    rejected = LoopResult(status="examine_rejected", finding=None, diff=None, acm_entry="EXAMINE REJECTED: unreadable")
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=rejected):
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert "Convergence" not in result.output
    assert "failure streak: 3" in result.output


def test_redesign_argument_stops_the_loop(tmp_path: Path) -> None:
    (tmp_path / ".ai-steward.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")
    redesign = LoopResult(status="redesign_proposed", finding=None, diff=None, acm_entry="redesign argued")
    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", return_value=redesign) as mock_run:
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "REDESIGN ARGUED" in result.output
    assert mock_run.call_count == 1


def test_spend_limit_is_the_grant_budget_narrowed_by_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The grant sets the ceiling; config may lower it, never raise it; no grant, no spending."""
    from conftest import write_grant

    from ai_steward.cli import _spend_limit
    from ai_steward.config import AiStewardConfig, ModelAssignment

    models = ModelAssignment(analyze="m", propose="m", act="m", verify="m", judge="m")
    loose = AiStewardConfig(repo=tmp_path, models=models, budget_usd=5.0)
    tight = AiStewardConfig(repo=tmp_path, models=models, budget_usd=0.01)

    assert _spend_limit(tmp_path, loose) == (None, "no current grant")
    write_grant(tmp_path, budget="0.05")
    assert _spend_limit(tmp_path, loose)[0] == 0.05
    assert _spend_limit(tmp_path, tight)[0] == 0.01
    write_grant(tmp_path, budget="0.02")  # narrowed mid-run: the next read sees it
    assert _spend_limit(tmp_path, loose)[0] == 0.02

    import ai_steward.grant as grant_module
    from datetime import datetime, timezone

    # the grant expires mid-run: the next call has no limit
    monkeypatch.setattr(grant_module, "_clock", lambda: datetime(3000, 1, 1, tzinfo=timezone.utc))
    assert _spend_limit(tmp_path, loose) == (None, "no current grant")


def test_run_loop_batches_proposals_on_review_branch(tmp_path: Path) -> None:
    """End-to-end with real git: 2 proposals, then convergence.

    The loop must not halt on the clean-tree gate: proposals commit to a
    review branch, the loop continues, and at exit HEAD is back on main
    with both proposals reviewable as one branch diff.
    """
    import subprocess as sp

    def git(*args: str) -> sp.CompletedProcess:
        return sp.run(["git", *args], cwd=tmp_path, capture_output=True, text=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@test.com")
    git("config", "user.name", "Test")
    (tmp_path / "seed.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "goal.md").write_text(
        "<!-- current-goal: complete -->\n```ai-steward-grant\n"
        "revision: 1\nallowed: ['**/*']\nbudget_usd: 1.0\n"
        "expires: 2999-01-01T00:00:00Z\nsafe_state: stop\n```\n<!-- goal-history -->\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-m", "seed")
    (tmp_path / ".ai-steward.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")

    proposed = LoopResult(
        status="proposed", finding=_make_finding(), diff="d", acm_entry="e"
    )
    nothing = LoopResult(
        status="nothing_found", finding=None, diff=None, acm_entry="EXAMINE: no finding"
    )
    calls = iter([proposed, proposed, nothing, nothing])

    def fake_pipeline(*_a: object, **_k: object) -> LoopResult:
        r = next(calls)
        if r.status == "proposed":
            # The real pipeline applies the change before run-loop sees the
            # result; the mock must too, or there is nothing to commit.
            assert r.finding is not None
            target = tmp_path / r.finding.file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                f"# proposed change {calls.__length_hint__()}\n", encoding="utf-8"
            )
        return r

    runner = CliRunner()
    with patch("ai_steward.cli.pipeline_run", side_effect=fake_pipeline), \
         patch("ai_steward.cli.propose_goal_phase", return_value=("proposal", 10, 5)), \
         patch("ai_steward.cli.write_goal_proposal",
               return_value=tmp_path / ".acm" / "goal_proposal.md"):
        result = runner.invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "Convergence" in result.output
    assert "Review batch" in result.output
    # Back on main; the review branch holds exactly 2 proposal commits
    assert git("symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    branches = git("branch", "--list", "ai-steward/review/*").stdout
    assert branches.strip(), "review branch should exist"
    review = branches.strip().lstrip("* ").splitlines()[0].strip()
    count = git("rev-list", "--count", f"main..{review}").stdout.strip()
    assert count == "2"


@pytest.mark.parametrize(("second", "ending"), [
    ("nothing_found", "Convergence"),
    ("budget_exhausted", "Budget limit reached"),
])
def test_recorded_cycles_do_not_block_the_next_cycle(tmp_path: Path, second: str, ending: str) -> None:
    """A record in an in-repo trail is committed to the review branch, so the clean-tree
    gate lets the next cycle run, and a budget stop does not leave it on the base branch."""
    import subprocess as sp

    from ai_steward.pipeline.loop import _is_git_clean

    def git(*args: str) -> sp.CompletedProcess:
        return sp.run(["git", *args], cwd=tmp_path, capture_output=True, text=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@test.com")
    git("config", "user.name", "Test")
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "audit-trail.md").write_text("# trail\n", encoding="utf-8")
    (tmp_path / ".acm" / "goal.md").write_text(
        "<!-- current-goal: complete -->\n```ai-steward-grant\n"
        "revision: 1\nallowed: ['**/*']\nbudget_usd: 1.0\n"
        "expires: 2999-01-01T00:00:00Z\nsafe_state: stop\n```\n<!-- goal-history -->\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-m", "seed")
    (tmp_path / ".ai-steward.yaml").write_text(_MINIMAL_CONFIG, encoding="utf-8")

    statuses = iter(["nothing_found", second])

    def silence(*_a: object, **_k: object) -> LoopResult:
        if not _is_git_clean(tmp_path):
            return LoopResult(status="preflight_failed", finding=None, diff=None, acm_entry="",
                              preflight_failure="working tree has uncommitted changes")
        with (tmp_path / ".acm" / "audit-trail.md").open("a", encoding="utf-8") as fh:
            fh.write("silence\n")
        return LoopResult(status=next(statuses), finding=None, diff=None, acm_entry="recorded")

    with patch("ai_steward.cli.pipeline_run", side_effect=silence), \
         patch("ai_steward.cli.propose_goal_phase", return_value=("proposal", 1, 1)), \
         patch("ai_steward.cli.write_goal_proposal", return_value=tmp_path / "p.md"):
        result = CliRunner().invoke(main, ["run-loop", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert ending in result.output
    assert git("symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    assert _is_git_clean(tmp_path)
    review = git("branch", "--list", "ai-steward/review/*").stdout.strip().lstrip("* ")
    assert git("rev-list", "--count", f"main..{review}").stdout.strip() == "2"


def test_doctor_reports_all_failures_with_remediation(tmp_path: Path) -> None:
    """A bare directory fails the setup checks in one pass, each with a fix."""
    runner = CliRunner()
    with patch("ai_steward.cli.is_reachable", return_value=False):
        result = runner.invoke(main, ["doctor", str(tmp_path)])

    assert result.exit_code == 1
    assert "git repository" in result.output
    assert "config present" in result.output
    assert "ai-steward init" in result.output
    assert "goal written" in result.output
    assert "check(s) failing" in result.output


def test_doctor_detects_untouched_template_goal(tmp_path: Path) -> None:
    """The silent setup failure: template markers still in goal.md."""
    runner = CliRunner()
    runner.invoke(main, ["init", str(tmp_path)])  # creates config + template goal
    with patch("ai_steward.cli.is_reachable", return_value=False), \
         patch("ai_steward.cli.run_verify_command", return_value=(True, 0)):
        result = runner.invoke(main, ["doctor", str(tmp_path)])

    assert result.exit_code == 1
    assert "untouched template" in result.output
    # init's example grant is unconfirmed until the principal retags it
    assert "[FAIL] grant current" in result.output


def test_doctor_passes_when_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """All checks green -> exit 0 and the run-loop pointer."""
    import subprocess as sp

    def git(*args: str) -> sp.CompletedProcess:
        return sp.run(["git", *args], cwd=tmp_path, capture_output=True, text=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@test.com")
    git("config", "user.name", "Test")
    (tmp_path / "seed.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "seed")

    runner = CliRunner()
    runner.invoke(main, ["init", str(tmp_path)])
    # Operator writes a real goal (removes the template markers)
    (tmp_path / ".acm" / "goal.md").write_text(
        "# Goal\n\nImprove type safety across the codebase.\n\n"
        "```ai-steward-grant\nrevision: 2\nallowed: [\"**\"]\nbudget_usd: 5\nexpires: 2999-01-01T00:00:00Z\nsafe_state: Stop.\n```\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    with patch("ai_steward.cli.is_reachable", return_value=True), \
         patch("ai_steward.cli.run_verify_command", return_value=(True, 42)):
        result = runner.invoke(main, ["doctor", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "All checks pass" in result.output
    assert "baseline verify green (42 tests)" in result.output
    assert "grant current (revision 2)" in result.output


def test_doctor_covers_every_preflight_gate() -> None:
    """Drift guard: doctor must share code with every gate preflight() enforces.

    If a gate is added to preflight() without a matching doctor check, this
    test fails CI -- doctor can never silently lag the pipeline.
    """
    import inspect

    from ai_steward import cli
    from ai_steward.pipeline import loop

    preflight_src = inspect.getsource(loop.preflight)
    doctor_src = inspect.getsource(cli.doctor.callback)  # unwrap the click Command
    for gate in ("_is_git_installed", "_is_git_repo", "is_reachable", "run_verify_command"):
        assert gate in preflight_src, f"test assumption broken: {gate} left preflight()"
        assert gate in doctor_src, f"doctor missing coverage for preflight gate: {gate}"
    assert "load_grant" in inspect.getsource(loop.run), "run() no longer checks the grant"
    assert "load_grant" in doctor_src, "doctor missing coverage for the grant gate"

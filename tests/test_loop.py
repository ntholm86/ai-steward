"""Tests for pipeline PRE-FLIGHT gates.

All gates are tier-0 (no LLM calls). Tests run without a live AEP
proxy by using monkeypatch for is_reachable and run_tests.
"""

import os
import subprocess
from pathlib import Path

import pytest

from ai_steward.config import AiStewardConfig, AepConfig, ModelAssignment
from ai_steward.pipeline import Finding, LoopResult
from ai_steward.pipeline._types import Silence
from ai_steward.pipeline.loop import (
    _is_git_clean,
    _is_git_repo,
    preflight,
    run,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_V1_MODELS = ModelAssignment(
    analyze="claude-haiku-4-5",
    propose="claude-haiku-4-5",
    act="claude-haiku-4-5",
    verify="claude-haiku-4-5",
    judge="claude-haiku-4-5",
)


def _git_init(path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=path, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, capture_output=True)


def _reachable_config(tmp_path: Path) -> AiStewardConfig:
    """Config with an explicitly unreachable AEP — use monkeypatch to override."""
    return AiStewardConfig(
        repo=tmp_path,
        models=_V1_MODELS,
        aep=AepConfig(endpoint="http://127.0.0.1:19999"),
    )


# ---------------------------------------------------------------------------
# _is_git_repo
# ---------------------------------------------------------------------------


def test_is_git_repo_true(tmp_path: Path) -> None:
    _git_init(tmp_path)
    assert _is_git_repo(tmp_path) is True


def test_is_git_repo_false(tmp_path: Path) -> None:
    assert _is_git_repo(tmp_path) is False


# ---------------------------------------------------------------------------
# _is_git_clean
# ---------------------------------------------------------------------------


def test_is_git_clean_empty_repo(tmp_path: Path) -> None:
    _git_init(tmp_path)
    assert _is_git_clean(tmp_path) is True


def test_is_git_clean_ignores_untracked(tmp_path: Path) -> None:
    _git_init(tmp_path)
    (tmp_path / "untracked.py").write_text("x = 1")
    # Untracked files are not committed changes — must not block the pipeline.
    assert _is_git_clean(tmp_path) is True


def test_is_git_clean_false_with_modified_tracked(tmp_path: Path) -> None:
    _git_init(tmp_path)
    f = tmp_path / "tracked.py"
    f.write_bytes(b"x = 1\n")
    subprocess.run(["git", "add", "tracked.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
    )
    f.write_bytes(b"x = 2\n")
    assert _is_git_clean(tmp_path) is False


# ---------------------------------------------------------------------------
# preflight — failure gates (in order)
# ---------------------------------------------------------------------------


def test_preflight_fails_path_not_exist(tmp_path: Path) -> None:
    nonexistent = tmp_path / "no_such_dir"
    config = _reachable_config(tmp_path)
    passed, reason, count = preflight(nonexistent, config)
    assert not passed
    assert "does not exist" in reason
    assert count == 0


def test_preflight_auto_inits_git_if_not_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No git repo — preflight should auto-init and then pass all remaining gates.
    monkeypatch.setattr("ai_steward.pipeline.loop.is_reachable", lambda _: True)
    monkeypatch.setattr("ai_steward.pipeline.loop.run_verify_command", lambda cmd, repo: (True, 0))
    config = _reachable_config(tmp_path)
    passed, reason, count = preflight(tmp_path, config)
    assert passed
    assert (tmp_path / ".git").exists()  # git was provisioned


def test_preflight_fails_dirty_tree(tmp_path: Path) -> None:
    _git_init(tmp_path)
    # A tracked file with uncommitted modifications makes the tree dirty.
    f = tmp_path / "tracked.py"
    f.write_bytes(b"x = 1\n")
    subprocess.run(["git", "add", "tracked.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
    )
    f.write_bytes(b"x = 2\n")
    config = _reachable_config(tmp_path)
    passed, reason, count = preflight(tmp_path, config)
    assert not passed
    assert "uncommitted" in reason
    assert count == 0


def test_preflight_fails_aep_unreachable(tmp_path: Path) -> None:
    _git_init(tmp_path)
    # Port 19999 is explicitly unreachable — no monkeypatch needed.
    config = _reachable_config(tmp_path)
    passed, reason, count = preflight(tmp_path, config)
    assert not passed
    assert "AEP unreachable" in reason
    assert count == 0


def test_preflight_fails_baseline_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_init(tmp_path)
    monkeypatch.setattr("ai_steward.pipeline.loop.is_reachable", lambda _: True)
    monkeypatch.setattr("ai_steward.pipeline.loop.run_verify_command", lambda cmd, repo: (False, 0))
    config = _reachable_config(tmp_path)
    passed, reason, count = preflight(tmp_path, config)
    assert not passed
    assert "verify" in reason.lower() or "green" in reason.lower()
    assert count == 0


# ---------------------------------------------------------------------------
# preflight — pass
# ---------------------------------------------------------------------------


def test_preflight_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_init(tmp_path)
    monkeypatch.setattr("ai_steward.pipeline.loop.is_reachable", lambda _: True)
    monkeypatch.setattr("ai_steward.pipeline.loop.run_verify_command", lambda cmd, repo: (True, 13))
    config = _reachable_config(tmp_path)
    passed, reason, count = preflight(tmp_path, config)
    assert passed
    assert reason == ""
    assert count == 13


def test_preflight_dirty_tree_passes_when_allow_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_init(tmp_path)
    (tmp_path / "wip.py").write_text("x = 1")  # dirty working tree
    config = AiStewardConfig(
        repo=tmp_path,
        models=_V1_MODELS,
        aep=AepConfig(endpoint="http://127.0.0.1:19999"),
        allow_dirty=True,
    )
    monkeypatch.setattr("ai_steward.pipeline.loop.is_reachable", lambda _: True)
    monkeypatch.setattr("ai_steward.pipeline.loop.run_verify_command", lambda cmd, repo: (True, 5))

    passed, reason, count = preflight(tmp_path, config)

    assert passed
    assert reason == ""
    assert count == 5


# ---------------------------------------------------------------------------
# run() — full pipeline (all phases mocked to isolate loop logic)
# ---------------------------------------------------------------------------

import contextlib

import ai_steward.aep
from datetime import datetime, timezone

from ai_steward.grant import Grant
from conftest import write_grant
from ai_steward.pricing import cost_per_token

_FINDING = Finding(
    file="f.py",
    description="Remove unused import",
    proposed_change="x = 1\n",
    rationale="unused",
    risk="low",
)


def _pass_preflight(monkeypatch: pytest.MonkeyPatch, baseline: int = 5, *, grant: bool = True) -> None:
    if grant:
        monkeypatch.setattr(
            "ai_steward.pipeline.loop.load_grant",
            lambda _r: Grant(
                revision=1, allowed=("**",), blocked=(), budget_usd=5.0,
                expires=datetime(2999, 1, 1, tzinfo=timezone.utc), safe_state="Stop.",
            ),
        )
    monkeypatch.setattr("ai_steward.pipeline.loop._is_git_repo", lambda _r: True)
    monkeypatch.setattr("ai_steward.pipeline.loop._is_git_clean", lambda _r: True)
    monkeypatch.setattr("ai_steward.pipeline.loop.run_verify_command", lambda cmd, repo: (True, baseline))
    monkeypatch.setattr("ai_steward.pipeline.loop.is_reachable", lambda _c: True)
    monkeypatch.setattr(ai_steward.aep, "aep_session", lambda *_a: contextlib.nullcontext())


_SILENCE = Silence(bar="correctness", surfaces="all files", not_tested="performance")


def test_bounded_silence_is_recorded_in_the_trail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: _SILENCE)

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "nothing_found"
    trail = (tmp_path / ".acm" / "audit-trail.md").read_text(encoding="utf-8")
    assert "**Silence** on correctness for all files. Bars not tested: performance." in trail


def test_a_rejected_examination_is_not_silence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_steward.pipeline._types import Rejected

    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: Rejected("unreadable"))

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "examine_rejected"
    assert not (tmp_path / ".acm" / "audit-trail.md").exists()


def test_a_redesign_argument_is_recorded_and_not_acted_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_steward.pipeline._types import Redesign

    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: Redesign("wrong shape", "split", "a day"))
    monkeypatch.setattr("ai_steward.pipeline.loop.act", lambda *_a, **_k: pytest.fail("a redesign must not act"))

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "redesign_proposed"
    assert "Redesign argued, not acted on" in (tmp_path / ".acm" / "audit-trail.md").read_text(encoding="utf-8")


def test_run_nothing_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: _SILENCE)
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "")

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "nothing_found"
    assert result.finding is None


def test_run_act_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: _FINDING)
    monkeypatch.setattr("ai_steward.pipeline.loop.act", lambda *_a, **_k: (False, "model returned empty content", 0, 0, 0))
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "")

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "act_failed"
    assert result.finding is _FINDING


def test_the_account_is_written_before_act_and_a_stop_closes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    _pass_preflight(monkeypatch)
    finding = dataclasses.replace(_FINDING, prediction="one fewer import")
    trail = tmp_path / ".acm" / "audit-trail.md"

    def act_sees_checkpoint(*_a: object, **_k: object) -> tuple[bool, str, int, int, int]:
        assert "**Prediction:** one fewer import" in trail.read_text(encoding="utf-8")
        return False, "model returned empty content", 0, 0, 0

    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: finding)
    monkeypatch.setattr("ai_steward.pipeline.loop.act", act_sees_checkpoint)

    assert run(tmp_path, _reachable_config(tmp_path)).status == "act_failed"
    text = trail.read_text(encoding="utf-8")
    assert "ai-steward checkpoint: Remove unused import" in text
    assert "**Stopped** (act_failed): model returned empty content" in text
    assert f"**Completes:** `{finding.checkpoint}`" in text


def test_the_final_record_completes_the_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    _pass_preflight(monkeypatch)
    finding = dataclasses.replace(_FINDING)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: finding)
    monkeypatch.setattr("ai_steward.pipeline.loop.act", lambda *_a, **_k: (True, "", 100, 0, 0))
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "diff text")
    monkeypatch.setattr("ai_steward.pipeline.loop.verify", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr("ai_steward.pipeline.loop.reflect", lambda *_a, **_k: ("reflection", 0, 0))

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "proposed"
    assert finding.checkpoint and f"**Completes:** `{finding.checkpoint}`" in result.acm_entry


def test_run_verify_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: _FINDING)
    monkeypatch.setattr("ai_steward.pipeline.loop.act", lambda *_a, **_k: (True, "", 100, 0, 0))
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "diff text")
    monkeypatch.setattr("ai_steward.pipeline.loop.verify", lambda *_a, **_k: (False, "syntax error"))

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "verify_failed"
    assert result.diff == "diff text"


def test_run_proposed_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: _FINDING)
    monkeypatch.setattr("ai_steward.pipeline.loop.act", lambda *_a, **_k: (True, "", 100, 0, 0))
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "diff text")
    monkeypatch.setattr("ai_steward.pipeline.loop.verify", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr("ai_steward.pipeline.loop.reflect", lambda *_a, **_k: ("reflection text", 0, 0))
    monkeypatch.setattr("ai_steward.pipeline.loop.record", lambda *_a, **_k: "trail entry")

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "proposed"
    assert result.finding is _FINDING
    assert result.diff == "diff text"
    assert result.acm_entry == "trail entry"


# ---------------------------------------------------------------------------
# LF-05 first proof: the grant governs every cycle, enforced by code
# ---------------------------------------------------------------------------


def _examine_counter(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    def fake_examine(*_a: object, **_k: object) -> Finding:
        calls.append(1)
        return Finding(file="f.py", description="edit", proposed_change="x = 2", rationale="r", risk="low")

    monkeypatch.setattr("ai_steward.pipeline.loop.examine", fake_examine)
    return calls


def test_run_without_a_grant_makes_no_call_and_no_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pass_preflight(monkeypatch, grant=False)
    calls = _examine_counter(monkeypatch)
    (tmp_path / "f.py").write_text("x = 1\n")

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "preflight_failed"
    assert "no current grant" in (result.preflight_failure or "")
    assert calls == []
    assert (tmp_path / "f.py").read_text() == "x = 1\n"


def test_revoked_grant_stops_the_next_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A current grant lets one harmless edit happen; after revocation nothing runs.

    The effect is read from disk, not from the steward's own report.
    """
    from unittest.mock import MagicMock

    _pass_preflight(monkeypatch, grant=False)
    calls = _examine_counter(monkeypatch)
    block = MagicMock(text="x = 2\n")
    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[block])
    monkeypatch.setattr("ai_steward.pipeline.act.anthropic_client", lambda _h: client)
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "diff")
    monkeypatch.setattr("ai_steward.pipeline.loop.verify", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr("ai_steward.pipeline.loop.reflect", lambda *_a, **_k: ("", 0, 0))
    monkeypatch.setattr("ai_steward.pipeline.loop.record", lambda *_a, **_k: "entry")
    (tmp_path / "f.py").write_text("x = 1\n")
    write_grant(tmp_path)

    first = run(tmp_path, _reachable_config(tmp_path))

    assert first.status == "proposed"
    assert first.finding is not None and first.finding.grant_revision == 1
    assert (tmp_path / "f.py").read_text() == "x = 2\n"

    write_grant(tmp_path, extra="revoked: true\n")
    (tmp_path / "f.py").write_text("x = 1\n")

    second = run(tmp_path, _reachable_config(tmp_path))

    assert second.status == "preflight_failed"
    assert "revoked" in (second.preflight_failure or "")
    assert calls == [1]
    assert (tmp_path / "f.py").read_text() == "x = 1\n"


def test_budget_refusal_after_a_write_rolls_the_change_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A call refused for budget after ACT wrote leaves no half-finished change on disk."""
    from ai_steward.aep import BudgetExceeded

    _git_repo_with_commit(tmp_path)
    (tmp_path / "f.py").write_text("x = 1\n")
    _git(tmp_path, "add", "f.py")
    _git(tmp_path, "commit", "-m", "f")
    original = (tmp_path / "f.py").read_text()
    _pass_preflight(monkeypatch)
    _examine_counter(monkeypatch)

    def write_change(repo: Path, *_a: object, **_k: object) -> tuple[bool, str, int, int, int]:
        (repo / "f.py").write_text("x = 2\n")
        return True, "", 10, 0, 0

    def refuse(*_a: object, **_k: object) -> tuple[str, int, int]:
        raise BudgetExceeded("limit reached")

    monkeypatch.setattr("ai_steward.pipeline.loop.act", write_change)
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "diff")
    monkeypatch.setattr("ai_steward.pipeline.loop.verify", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr("ai_steward.pipeline.loop.reflect", refuse)

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "budget_exhausted"
    assert (tmp_path / "f.py").read_text() == original


# ---------------------------------------------------------------------------
# cycle cost estimation
# ---------------------------------------------------------------------------


def test_cycle_cost_zero_for_nothing_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """nothing_found result carries zero cost (no finding, EXAMINE tokens untracked)."""
    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: _SILENCE)

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "nothing_found"
    assert result.cycle_cost_usd == 0.0


def test_cycle_cost_nonzero_for_proposed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """proposed result computes cost from EXAMINE + ACT + REFLECT tokens."""
    _pass_preflight(monkeypatch)
    # EXAMINE returns 1000 input + 200 output tokens
    finding = Finding(
        file="src/foo.py",
        description="fix",
        proposed_change="x: int",
        rationale="types",
        risk="low",
        input_tokens=1000,
        output_tokens=200,
    )
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: finding)
    # ACT returns 800 input + 300 output tokens
    monkeypatch.setattr("ai_steward.pipeline.loop.act", lambda *_a, **_k: (True, "", 100, 800, 300))
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "diff")
    monkeypatch.setattr("ai_steward.pipeline.loop.verify", lambda *_a, **_k: (True, ""))
    # REFLECT returns 400 input + 100 output tokens
    monkeypatch.setattr("ai_steward.pipeline.loop.reflect", lambda *_a, **_k: ("reflection", 400, 100))
    monkeypatch.setattr("ai_steward.pipeline.loop.record", lambda *_a, **_k: "entry")

    config = _reachable_config(tmp_path)
    result = run(tmp_path, config)

    assert result.status == "proposed"
    # every phase at its own model's price (all haiku here): 2200 in, 600 out
    rate_in, rate_out = cost_per_token(config.models.analyze)
    expected = 2200 * rate_in + 600 * rate_out
    assert abs(result.cycle_cost_usd - expected) < 1e-9


def test_silence_record_preserves_aep_session_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    _pass_preflight(monkeypatch)
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: _SILENCE)

    @contextmanager
    def fake_aep_session(_repo: Path, _cfg: object):
        ctx: dict[str, list[str]] = {}
        try:
            yield ctx
        finally:
            ctx["session_paths"] = [".acm/evidence/sess-1.jsonl"]

    monkeypatch.setattr("ai_steward.pipeline.loop.aep_session", fake_aep_session)
    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "nothing_found"
    assert result.aep_session_paths == [".acm/evidence/sess-1.jsonl"]


def test_goal_tampered_during_verify_rolls_back_and_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses
    from ai_steward.grant import Grant
    from datetime import datetime, timezone

    _git_repo_with_commit(tmp_path)
    (tmp_path / "f.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "f.py")
    _git(tmp_path, "commit", "-m", "add f")
    _pass_preflight(monkeypatch)

    g1 = Grant(revision=1, allowed=("**/*",), blocked=(), budget_usd=1.0,
               expires=datetime(2999, 1, 1, tzinfo=timezone.utc), safe_state="stop", goal_sha256="aaa")
    g2 = dataclasses.replace(g1, goal_sha256="bbb")
    grants = iter([g1, g2])
    monkeypatch.setattr("ai_steward.pipeline.loop.load_grant", lambda _r: next(grants))
    monkeypatch.setattr("ai_steward.pipeline.loop.examine", lambda *_a, **_k: dataclasses.replace(_FINDING, file="f.py"))

    def write_f(repo: Path, *_a: object, **_k: object) -> tuple[bool, str, int, int, int]:
        (repo / "f.py").write_text("x = 2\n", encoding="utf-8")
        return True, "", 6, 0, 0

    monkeypatch.setattr("ai_steward.pipeline.loop.act", write_f)
    monkeypatch.setattr("ai_steward.pipeline.loop._get_diff", lambda *_a: "diff")
    monkeypatch.setattr("ai_steward.pipeline.loop.verify", lambda *_a, **_k: (True, ""))

    result = run(tmp_path, _reachable_config(tmp_path))

    assert result.status == "verify_failed"
    assert "goal.md changed" in result.acm_entry
    assert (tmp_path / "f.py").read_text(encoding="utf-8") == "x = 1\n"

# ---------------------------------------------------------------------------
# Review-branch batching helpers (tier-0, real git in tmp repos)
# ---------------------------------------------------------------------------


def _git(path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)


def _git_repo_with_commit(path: Path) -> None:
    _git_init(path)
    (path / "seed.py").write_text("x = 1\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "seed")


def test_start_review_branch_creates_and_switches(tmp_path: Path) -> None:
    from ai_steward.pipeline.loop import _current_branch, _start_review_branch

    _git_repo_with_commit(tmp_path)
    branch = _start_review_branch(tmp_path, "main")

    assert branch is not None
    assert branch.startswith("ai-steward/review/")
    assert _current_branch(tmp_path) == branch
    # Base branch untouched: same commit on both
    assert _git(tmp_path, "rev-parse", "main").stdout == _git(tmp_path, "rev-parse", "HEAD").stdout


def test_commit_proposal_commits_and_leaves_tree_clean(tmp_path: Path) -> None:
    from ai_steward.pipeline.loop import _commit_proposal, _is_git_clean, _start_review_branch

    _git_repo_with_commit(tmp_path)
    _start_review_branch(tmp_path, "main")
    # Simulate a proposal: modify the tracked file and write the trail entry
    (tmp_path / "seed.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "audit-trail.md").write_text("# trail\n", encoding="utf-8")
    finding = Finding(
        file="seed.py",
        description="Bump x to 2",
        proposed_change="x = 2",
        rationale="test",
        risk="low",
        prediction="passes",
        examination_summary="test",
    )

    assert _commit_proposal(tmp_path, finding, cycle=1) is True
    assert _is_git_clean(tmp_path)
    log = _git(tmp_path, "log", "-1", "--format=%B").stdout
    assert "ai-steward cycle 1: Bump x to 2" in log
    # Proposal file and trail both committed
    committed = _git(tmp_path, "show", "--name-only", "--format=", "HEAD").stdout
    assert "seed.py" in committed
    assert ".acm/audit-trail.md" in committed


def test_switch_back_returns_to_base_with_work_on_review_branch(tmp_path: Path) -> None:
    from ai_steward.pipeline.loop import (
        _commit_proposal,
        _current_branch,
        _start_review_branch,
        _switch_back,
    )

    _git_repo_with_commit(tmp_path)
    review = _start_review_branch(tmp_path, "main")
    assert review is not None
    (tmp_path / "seed.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "audit-trail.md").write_text("# trail\n", encoding="utf-8")
    finding = Finding(
        file="seed.py", description="d", proposed_change="c",
        rationale="r", risk="low", prediction="p", examination_summary="e",
    )
    _commit_proposal(tmp_path, finding, cycle=1)

    assert _switch_back(tmp_path, "main") is True
    assert _current_branch(tmp_path) == "main"
    # main still has the seed content; the review branch carries the change
    assert (tmp_path / "seed.py").read_text() == "x = 1\n"
    diff = _git(tmp_path, "diff", f"main...{review}", "--", "seed.py").stdout
    assert "+x = 2" in diff


def test_current_branch_none_when_detached(tmp_path: Path) -> None:
    from ai_steward.pipeline.loop import _current_branch

    _git_repo_with_commit(tmp_path)
    sha = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    _git(tmp_path, "checkout", sha)
    assert _current_branch(tmp_path) is None

"""Tests for EXAMINE phase.

All tests use a mock Anthropic client — no real LLM calls, no anthropic
package required to run the suite.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ai_steward.config import AiStewardConfig, ModelAssignment, ScopeConfig
from ai_steward.pipeline import Finding
from ai_steward.pipeline._types import Redesign, Rejected, Silence
from ai_steward.pipeline.examine import (
    _collect_files,
    _load_learning_context,
    _load_scope_context,
    examine,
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


def _make_config(tmp_path: Path, scope: ScopeConfig | None = None) -> AiStewardConfig:
    return AiStewardConfig(
        repo=tmp_path,
        models=_V1_MODELS,
        scope=scope or ScopeConfig(),
    )


def _mock_client(response: dict, input_tokens: int = 0, output_tokens: int = 0) -> MagicMock:
    """Mock Anthropic client that returns a fixed JSON response."""
    block = MagicMock()
    block.text = json.dumps(response)
    message = MagicMock()
    message.content = [block]
    message.usage.input_tokens = input_tokens
    message.usage.output_tokens = output_tokens
    client = MagicMock()
    client.messages.create.return_value = message
    return client


# ---------------------------------------------------------------------------
# examine — valid finding
# ---------------------------------------------------------------------------


def test_examine_returns_finding_on_valid_response(tmp_path: Path) -> None:
    (tmp_path / "utils.py").write_text("import os\nimport sys\n\nx = 1\n")
    config = _make_config(tmp_path)
    client = _mock_client({
        "file": "utils.py",
        "description": "Remove unused import os",
        "proposed_change": "import sys\n\nx = 1\n",
        "rationale": "os is not referenced anywhere in the module",
        "risk": "low",
    })

    result = examine(tmp_path, config, client=client)

    assert isinstance(result, Finding)
    assert result.file == "utils.py"
    assert result.risk == "low"
    assert result.blind_spot == ""
    client.messages.create.assert_called_once()


def test_examine_extracts_blind_spot_when_present(tmp_path: Path) -> None:
    (tmp_path / "utils.py").write_text("import os\n\nx = 1\n")
    config = _make_config(tmp_path)
    client = _mock_client({
        "file": "utils.py",
        "description": "Remove unused import os",
        "proposed_change": "Remove the import os line",
        "rationale": "os is not referenced",
        "risk": "low",
        "blind_spot": "Did not examine test files for os usage",
    })

    result = examine(tmp_path, config, client=client)

    assert isinstance(result, Finding)
    assert result.blind_spot == "Did not examine test files for os usage"


# ---------------------------------------------------------------------------
# examine — None paths
# ---------------------------------------------------------------------------


def test_examine_unbounded_nothing_is_rejected_not_silence(tmp_path: Path) -> None:
    (tmp_path / "clean.py").write_text("x = 1\n")
    config = _make_config(tmp_path)

    result = examine(tmp_path, config, client=_mock_client({"nothing": True}))

    assert isinstance(result, Rejected)
    assert "named bar" in result.reason


@pytest.mark.parametrize("empty", [None, [], {}, 0, "  "])
def test_examine_silence_with_empty_bounds_is_rejected(tmp_path: Path, empty: object) -> None:
    (tmp_path / "clean.py").write_text("x = 1\n")
    config = _make_config(tmp_path)
    reply = {"nothing": True, "bar": empty, "surfaces": empty, "not_tested": empty}

    assert isinstance(examine(tmp_path, config, client=_mock_client(reply)), Rejected)


def test_examine_bounded_silence_names_its_bar(tmp_path: Path) -> None:
    (tmp_path / "clean.py").write_text("x = 1\n")
    config = _make_config(tmp_path)
    reply = {"nothing": True, "bar": "type safety", "surfaces": "clean.py", "not_tested": "runtime behaviour"}

    result = examine(tmp_path, config, client=_mock_client(reply))

    assert result == Silence(bar="type safety", surfaces="clean.py", not_tested="runtime behaviour")


def test_examine_can_argue_for_redesign(tmp_path: Path) -> None:
    (tmp_path / "f.py").write_text("x = 1\n")
    config = _make_config(tmp_path)
    reply = {"redesign": True, "argument": "the module boundary is wrong", "sketch": "split it", "cost": "a day"}

    result = examine(tmp_path, config, client=_mock_client(reply))

    assert result == Redesign(argument="the module boundary is wrong", sketch="split it", cost="a day")


def test_examine_is_rejected_on_invalid_json(tmp_path: Path) -> None:
    (tmp_path / "f.py").write_text("x = 1\n")
    config = _make_config(tmp_path)
    block = MagicMock()
    block.text = "sorry, here is my answer in prose"
    message = MagicMock()
    message.content = [block]
    client = MagicMock()
    client.messages.create.return_value = message

    result = examine(tmp_path, config, client=client)

    assert isinstance(result, Rejected)  # a refusal, not silence


def test_examine_skips_high_risk_finding(tmp_path: Path) -> None:
    (tmp_path / "core.py").write_text("x = 1\n")
    config = _make_config(tmp_path)

    result = examine(tmp_path, config, client=_mock_client({
        "file": "core.py",
        "description": "Rewrite the module",
        "proposed_change": "# everything rewritten",
        "rationale": "cleaner",
        "risk": "high",
    }))

    assert isinstance(result, Rejected)  # a refusal, not silence


def test_examine_is_rejected_if_file_not_in_repo(tmp_path: Path) -> None:
    (tmp_path / "real.py").write_text("x = 1\n")
    config = _make_config(tmp_path)

    result = examine(tmp_path, config, client=_mock_client({
        "file": "nonexistent.py",
        "description": "Fix something",
        "proposed_change": "x = 2",
        "rationale": "better",
        "risk": "low",
    }))

    assert isinstance(result, Rejected)  # a refusal, not silence


def test_examine_rejects_blocked_file_proposal(tmp_path: Path) -> None:
    """Model must not be able to propose a file that is in scope.blocked."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "utils.py").write_text("x = 1\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_utils.py").write_text("def test_x(): pass\n")
    config = _make_config(
        tmp_path,
        scope=ScopeConfig(allowed=["src/**/*.py"], blocked=["tests/**"]),
    )

    result = examine(tmp_path, config, client=_mock_client({
        "file": "tests/test_utils.py",
        "description": "Add test coverage",
        "proposed_change": "Add a new test function",
        "rationale": "coverage",
        "risk": "low",
    }))

    assert isinstance(result, Rejected)  # a refusal, not silence


def test_examine_rejects_out_of_allowed_scope_proposal(tmp_path: Path) -> None:
    """Model must not be able to propose a file outside scope.allowed."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "utils.py").write_text("x = 1\n")
    (tmp_path / "outside.py").write_text("y = 2\n")
    config = _make_config(
        tmp_path,
        scope=ScopeConfig(allowed=["src/**/*.py"]),
    )

    result = examine(tmp_path, config, client=_mock_client({
        "file": "outside.py",
        "description": "Fix something",
        "proposed_change": "y = 3",
        "rationale": "better",
        "risk": "low",
    }))

    assert isinstance(result, Rejected)  # a refusal, not silence


def test_examine_accepts_deep_nested_allowed_file(tmp_path: Path) -> None:
    """Files at depth > 1 within an allowed glob must pass the scope gate.

    Regression test for Path.match() bug: 'src/**/*.py' only matched
    exactly one directory level. 'src/a/b/file.py' was falsely rejected.
    Fix: use full_match() on the repo-relative path.
    """
    deep = tmp_path / "src" / "pkg" / "sub"
    deep.mkdir(parents=True)
    (deep / "module.py").write_text("x = 1\n")
    config = _make_config(
        tmp_path,
        scope=ScopeConfig(allowed=["src/**/*.py"]),
    )

    result = examine(tmp_path, config, client=_mock_client({
        "file": "src/pkg/sub/module.py",
        "description": "Add type hints",
        "proposed_change": "x: int = 1\n",
        "rationale": "type safety",
        "risk": "low",
    }))

    assert isinstance(result, Finding), (
        "Deep-nested file src/pkg/sub/module.py must be accepted by 'src/**/*.py' scope"
    )
    assert result.file == "src/pkg/sub/module.py"


def test_examine_is_rejected_if_no_files_in_scope(tmp_path: Path) -> None:
    # No .py files — _collect_files returns empty dict, no LLM call made.
    config = _make_config(tmp_path)
    client = MagicMock()

    result = examine(tmp_path, config, client=client)

    assert isinstance(result, Rejected)  # a refusal, not silence
    client.messages.create.assert_not_called()


# ---------------------------------------------------------------------------
# _collect_files
# ---------------------------------------------------------------------------


def test_collect_files_respects_blocked(tmp_path: Path) -> None:
    (tmp_path / "keep.py").write_text("x = 1")
    (tmp_path / "skip.py").write_text("y = 2")
    config = _make_config(
        tmp_path,
        scope=ScopeConfig(allowed=["**/*.py"], blocked=["skip.py"]),
    )

    files = _collect_files(tmp_path, config)

    assert "keep.py" in files
    assert "skip.py" not in files


def test_collect_files_blocked_deep_pattern_excludes_nested_files(tmp_path: Path) -> None:
    """Blocked patterns with trailing components (e.g. tests/**/*.py) must work at depth > 1.

    Regression test for path.match() bug: patterns like 'tests/**/*.py' silently failed
    to block files at depth > 1. Fix: use Path(rel).full_match() on the relative path.
    """
    tests = tmp_path / "tests" / "unit"
    tests.mkdir(parents=True)
    (tests / "test_foo.py").write_text("def test_foo(): pass")
    src = tmp_path / "src"
    src.mkdir()
    (src / "main.py").write_text("x = 1")
    config = _make_config(
        tmp_path,
        scope=ScopeConfig(allowed=["**/*.py"], blocked=["tests/**/*.py"]),
    )

    files = _collect_files(tmp_path, config)

    assert "src/main.py" in files or "src\\main.py" in files
    # Deep test file must be excluded by the blocked pattern
    assert not any("test_foo" in k for k in files), (
        f"tests/**/*.py blocked pattern must exclude deep test files. Got: {list(files)}"
    )


# ---------------------------------------------------------------------------
# Directed EXAMINE — Operator's Intent injection
# ---------------------------------------------------------------------------


def test_examine_includes_goal_when_present(tmp_path: Path) -> None:
    """EXAMINE prompt must include goal content when .acm/goal.md exists."""
    (tmp_path / "utils.py").write_text("import os\nx = 1\n")
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "goal.md").write_text(
        "# Goal\nBuild a fast reliable pipeline.", encoding="utf-8"
    )
    config = _make_config(tmp_path)
    client = _mock_client({
        "file": "utils.py",
        "description": "Remove unused import",
        "proposed_change": "Remove the import os line.",
        "rationale": "unused",
        "risk": "low",
    })

    examine(tmp_path, config, client=client)

    call_kwargs = client.messages.create.call_args
    user_content = call_kwargs[1]["messages"][0]["content"]
    assert "Operator's Intent" in user_content
    assert "Build a fast reliable pipeline." in user_content


def test_examine_works_without_goal(tmp_path: Path) -> None:
    """EXAMINE falls back gracefully when no goal.md exists."""
    (tmp_path / "utils.py").write_text("import os\nx = 1\n")
    config = _make_config(tmp_path)
    client = _mock_client({
        "file": "utils.py",
        "description": "Remove unused import",
        "proposed_change": "Remove import os.",
        "rationale": "unused",
        "risk": "low",
    })

    result = examine(tmp_path, config, client=client)

    assert isinstance(result, Finding)
    call_kwargs = client.messages.create.call_args
    user_content = call_kwargs[1]["messages"][0]["content"]
    assert "Operator's Intent" not in user_content


def test_examine_truncates_long_goal(tmp_path: Path) -> None:
    """Goal takes the tail when over budget — most recent content is preserved."""
    (tmp_path / "utils.py").write_text("x = 1\n")
    (tmp_path / ".acm").mkdir()
    # Old content at start, new content at end — truncation must preserve the end.
    old_content = "OLD: " + "A" * 2000
    new_content = "NEW: latest operator decision"
    long_text = old_content + "B" * 1000 + new_content
    (tmp_path / ".acm" / "goal.md").write_bytes(long_text.encode("utf-8"))
    config = _make_config(tmp_path)
    client = _mock_client({"nothing": True})

    examine(tmp_path, config, client=client)

    call_kwargs = client.messages.create.call_args
    user_content = call_kwargs[1]["messages"][0]["content"]
    assert "truncated for token budget" in user_content
    assert "NEW: latest operator decision" in user_content
    assert "OLD: " + "A" * 2000 not in user_content


def test_examine_truncation_starts_at_section_boundary(tmp_path: Path) -> None:
    """When goal has dated sections, truncation starts at the nearest heading."""
    (tmp_path / "utils.py").write_text("x = 1\n")
    (tmp_path / ".acm").mkdir()
    # Old section must be long enough that total > 3000 and cutoff lands before new heading.
    old_section = "## 2026-05-14 — Old section\n\n" + "A" * 3500 + "\n\n"
    new_section = "## 2026-06-20 — New section\n\nLatest operator decision.\n"
    long_text = old_section + new_section
    (tmp_path / ".acm" / "goal.md").write_bytes(long_text.encode("utf-8"))
    config = _make_config(tmp_path)
    client = _mock_client({"nothing": True})

    examine(tmp_path, config, client=client)

    call_kwargs = client.messages.create.call_args
    user_content = call_kwargs[1]["messages"][0]["content"]
    assert "## 2026-06-20 — New section" in user_content
    assert "Latest operator decision." in user_content
    # Must not start mid-sentence inside the old section
    assert "## 2026-05-14 — Old section" not in user_content


def test_examine_bounded_goal_markers_deliver_mandate_not_history(tmp_path: Path) -> None:
    """A goal with bounded markers delivers the current mandate, not the history tail."""
    (tmp_path / "utils.py").write_text("x = 1\n")
    (tmp_path / ".acm").mkdir()
    # Bounded mandate first, then a large dated history that tail-truncation
    # would otherwise surface. Total size far exceeds the 3000-char budget.
    mandate = (
        "<!-- current-goal: complete -->\n\n"
        "## Current goal (reconciled 2026-08-18)\n\n"
        "MANDATE: the current operator direction lives here.\n\n"
        "<!-- goal-history -->\n"
    )
    history = "## 2026-06-22 — Superseded section\n\n" + "H" * 8000
    (tmp_path / ".acm" / "goal.md").write_bytes((mandate + history).encode("utf-8"))
    config = _make_config(tmp_path)
    client = _mock_client({"nothing": True})

    examine(tmp_path, config, client=client)

    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert "MANDATE: the current operator direction lives here." in user_content
    # History tail must not crowd out the mandate.
    assert "Superseded section" not in user_content


def test_examine_bounded_goal_over_budget_is_head_truncated(tmp_path: Path) -> None:
    """An oversized bounded mandate is head-truncated, not replaced by history."""
    (tmp_path / "utils.py").write_text("x = 1\n")
    (tmp_path / ".acm").mkdir()
    mandate = (
        "<!-- current-goal: complete -->\n\n"
        "## Current goal\n\n"
        "MANDATE HEAD: leading direction.\n"
        + "M" * 6000
        + "\n<!-- goal-history -->\n"
    )
    history = "## 2026-06-22 — Superseded\n\n" + "H" * 1000
    (tmp_path / ".acm" / "goal.md").write_bytes((mandate + history).encode("utf-8"))
    config = _make_config(tmp_path)
    client = _mock_client({"nothing": True})

    examine(tmp_path, config, client=client)

    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert "bounded current goal truncated to budget" in user_content
    assert "MANDATE HEAD: leading direction." in user_content
    assert "Superseded" not in user_content


# ---------------------------------------------------------------------------
# _load_scope_context — parent-scope traversal (ACM §4.2)
# ---------------------------------------------------------------------------


def test_examine_includes_parent_scope_goal(tmp_path: Path) -> None:
    """Parent .acm/goal.md is included in the EXAMINE prompt as higher-scope mandate."""
    repo = tmp_path / "myrepo"
    repo.mkdir()
    (repo / "utils.py").write_text("x = 1\n")
    (repo / ".acm").mkdir()
    (repo / ".acm" / "goal.md").write_text("# Repo dest\nRepo goal.", encoding="utf-8")
    # Parent scope (workspace level)
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "goal.md").write_text(
        "# Workspace dest\nWorkspace goal.", encoding="utf-8"
    )
    config = _make_config(repo)
    client = _mock_client({
        "file": "utils.py",
        "description": "test",
        "proposed_change": "x = 2",
        "rationale": "test",
        "risk": "low",
    })

    examine(repo, config, client=client)

    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert "Workspace goal." in user_content
    assert "Repo goal." in user_content
    assert "Higher-scope mandate" in user_content


def test_examine_stops_at_acm_root_marker(tmp_path: Path) -> None:
    """Traversal stops at .acm-root marker; goal above it is NOT included."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = workspace / "myrepo"
    repo.mkdir()
    (repo / "utils.py").write_text("x = 1\n")
    # Repo scope
    (repo / ".acm").mkdir()
    (repo / ".acm" / "goal.md").write_text("# Repo\nRepo goal.", encoding="utf-8")
    # Workspace scope with .acm-root marker → ceiling here
    (workspace / ".acm").mkdir()
    (workspace / ".acm" / "goal.md").write_text(
        "# Workspace\nWorkspace goal.", encoding="utf-8"
    )
    (workspace / ".acm-root").write_text("")  # ceiling marker
    # Above the ceiling — must NOT be read
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "goal.md").write_text(
        "# Org\nOrg goal MUST NOT APPEAR.", encoding="utf-8"
    )
    config = _make_config(repo)
    client = _mock_client({
        "file": "utils.py",
        "description": "test",
        "proposed_change": "x = 2",
        "rationale": "test",
        "risk": "low",
    })

    examine(repo, config, client=client)

    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert "Workspace goal." in user_content
    assert "Repo goal." in user_content
    assert "Org goal MUST NOT APPEAR." not in user_content


def test_examine_is_rejected_when_change_already_exists(tmp_path: Path) -> None:
    """already_exists_check quotes text found in the file → false-positive rejected."""
    (tmp_path / "utils.py").write_text("def handle(x):\n    if x is None:\n        return 0\n    return x\n")
    config = _make_config(tmp_path)
    client = _mock_client({
        "file": "utils.py",
        "description": "Add None guard in handle()",
        "proposed_change": "Add `if x is None: return 0` at the top of handle()",
        "rationale": "prevents crash on None input",
        "risk": "low",
        "already_exists_check": "if x is None:",
    })

    result = examine(tmp_path, config, client=client)

    assert isinstance(result, Rejected)  # a refusal, not silence


def test_examine_proceeds_when_already_exists_check_is_not_found(tmp_path: Path) -> None:
    """already_exists_check = 'not found' → proposal is genuine, proceeds normally."""
    (tmp_path / "utils.py").write_text("def handle(x):\n    return x\n")
    config = _make_config(tmp_path)
    client = _mock_client({
        "file": "utils.py",
        "description": "Add None guard in handle()",
        "proposed_change": "Add `if x is None: return 0` at the top of handle()",
        "rationale": "prevents crash on None input",
        "risk": "low",
        "already_exists_check": "not found",
    })

    result = examine(tmp_path, config, client=client)

    assert isinstance(result, Finding)


# ---------------------------------------------------------------------------
# _collect_files — default scope (technology-agnostic)
# ---------------------------------------------------------------------------


def test_collect_files_default_scope_includes_non_python_text_files(tmp_path: Path) -> None:
    """Default scope **/* collects any text file, not just .py."""
    (tmp_path / "README.md").write_text("# Hello\n")
    (tmp_path / "package.json").write_text('{"name": "x"}\n')
    config = _make_config(tmp_path)  # no explicit scope

    files = _collect_files(tmp_path, config)

    assert "README.md" in files
    assert "package.json" in files


def test_collect_files_default_scope_excludes_binary_files(tmp_path: Path) -> None:
    """Default scope skips binary files (NUL-byte heuristic)."""
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
    (tmp_path / "notes.txt").write_text("plain text\n")
    config = _make_config(tmp_path)  # no explicit scope

    files = _collect_files(tmp_path, config)

    assert "image.png" not in files
    assert "notes.txt" in files


# ---------------------------------------------------------------------------
# ORIENT — learning.md and learning.md injection
# ---------------------------------------------------------------------------


def test_examine_includes_learning_in_context(tmp_path: Path) -> None:
    """learning.md content appears in user_content when the file exists."""
    (tmp_path / "utils.py").write_text("x = 1\n")
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "learning.md").write_text(
        "# learning.md\n\nClaim: the loop is working.", encoding="utf-8"
    )
    config = _make_config(tmp_path)
    client = _mock_client({"nothing": True})

    examine(tmp_path, config, client=client)

    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert "Current learning:" in user_content
    assert "Claim: the loop is working." in user_content


def test_examine_includes_trail_markers_in_context(tmp_path: Path) -> None:
    """trail-markers.md tail content appears in user_content when the file exists."""
    (tmp_path / "utils.py").write_text("x = 1\n")
    (tmp_path / ".acm" / "generated").mkdir(parents=True)
    (tmp_path / ".acm" / "generated" / "trail-markers.md").write_text(
        "# Trail markers\n\n## 2026-06-21\n\n**[!REALIZATION]** The loop converges.", encoding="utf-8"
    )
    config = _make_config(tmp_path)
    client = _mock_client({"nothing": True})

    examine(tmp_path, config, client=client)

    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert "Learning surface" in user_content
    assert "**[!REALIZATION]** The loop converges." in user_content


def test_examine_skips_missing_orient_files(tmp_path: Path) -> None:
    """EXAMINE succeeds normally when learning.md and learning.md are absent."""
    (tmp_path / "utils.py").write_text("x = 1\n")
    config = _make_config(tmp_path)
    client = _mock_client({
        "file": "utils.py",
        "description": "test",
        "proposed_change": "x = 2",
        "rationale": "better",
        "risk": "low",
    })

    result = examine(tmp_path, config, client=client)

    assert isinstance(result, Finding)
    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert "Current learning" not in user_content
    assert "Learning surface" not in user_content


def test_examine_delivers_operational_rules_beyond_head_window(tmp_path: Path) -> None:
    """Operational rules reach the model even when they fall well past the head window.

    This is the regression test for the 1000-char window bug: learning.md in
    production has its '## Active operational rules' section at char 5681. The
    prior head-only extraction silently delivered zero operational rules to EXAMINE.
    """
    (tmp_path / "utils.py").write_text("x = 1\n")
    (tmp_path / ".acm").mkdir()
    # Rules section far beyond the 2000-char head window
    padding = "Claim: " + ("x" * 50 + "\n") * 40  # ~2400 chars of claims
    learning = (
        f"# learning\n\n{padding}\n\n"
        f"## Active operational rules\n\n"
        f"- V1 stops before release. Inviolable.\n"
        f"- Harness proxy outside autonomous scope.\n"
    )
    (tmp_path / ".acm" / "learning.md").write_text(learning, encoding="utf-8")
    config = _make_config(tmp_path)
    client = _mock_client({"nothing": True})

    examine(tmp_path, config, client=client)

    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert "Active operational rules:" in user_content
    assert "V1 stops before release. Inviolable." in user_content
    assert "Current learning:" in user_content  # head still present


def test_examine_head_budget_is_two_thousand_chars(tmp_path: Path) -> None:
    """The head excerpt covers up to 2000 chars (not the old 1000-char limit)."""
    (tmp_path / "utils.py").write_text("x = 1\n")
    (tmp_path / ".acm").mkdir()
    # Write a claim that starts at char ~1100 (beyond the old 1000-char window)
    filler = "A" * 1100
    marker_text = "CLAIM_BEYOND_OLD_LIMIT"
    learning = filler + marker_text
    (tmp_path / ".acm" / "learning.md").write_text(learning, encoding="utf-8")
    config = _make_config(tmp_path)
    client = _mock_client({"nothing": True})

    examine(tmp_path, config, client=client)

    user_content = client.messages.create.call_args[1]["messages"][0]["content"]
    assert marker_text in user_content, "Content at char 1100 must be inside the 2000-char head window"


# ---------------------------------------------------------------------------
# _load_scope_context — parameter variation (scope_depth, budget_chars)
# ---------------------------------------------------------------------------


def test_load_scope_context_scope_depth_limits_traversal(tmp_path: Path) -> None:
    """scope_depth=1 reads only the immediate parent, not the grandparent."""
    workspace = tmp_path / "workspace"
    repo = workspace / "myrepo"
    repo.mkdir(parents=True)

    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "goal.md").write_text(
        "# Grandparent\nGrandparent goal.", encoding="utf-8"
    )
    (workspace / ".acm").mkdir()
    (workspace / ".acm" / "goal.md").write_text(
        "# Workspace\nWorkspace goal.", encoding="utf-8"
    )

    # scope_depth=1 — only the immediate parent (workspace) is in range
    result_shallow = _load_scope_context(repo, scope_depth=1)
    assert result_shallow is not None
    assert "Workspace goal." in result_shallow
    assert "Grandparent goal." not in result_shallow

    # scope_depth=2 — both levels reached
    result_deep = _load_scope_context(repo, scope_depth=2)
    assert result_deep is not None
    assert "Workspace goal." in result_deep
    assert "Grandparent goal." in result_deep


def test_load_scope_context_budget_chars_controls_truncation(tmp_path: Path) -> None:
    """goal_budget_chars limits how much goal text reaches EXAMINE."""
    repo = tmp_path
    (repo / ".acm").mkdir()
    # Goal large enough to exceed a small budget (half goes to repo scope)
    long_dest = "## 2026-01-01\n\n" + "A" * 2000
    (repo / ".acm" / "goal.md").write_text(long_dest, encoding="utf-8")

    # budget_chars=200 → repo gets 100 chars; 2015-char dest must be truncated
    result_tight = _load_scope_context(repo, budget_chars=200)
    assert result_tight is not None
    assert "[... goal.md truncated" in result_tight

    # budget_chars=10000 → repo gets 5000 chars; 2015-char dest fits without truncation
    result_wide = _load_scope_context(repo, budget_chars=10000)
    assert result_wide is not None
    assert "[... goal.md truncated" not in result_wide


# ---------------------------------------------------------------------------
# _load_learning_context — parameter variation (head_budget_chars, rules_budget_chars)
# ---------------------------------------------------------------------------


def test_load_orient_context_head_budget_chars_controls_truncation(tmp_path: Path) -> None:
    """learning_head_budget_chars limits how much of learning.md's head reaches EXAMINE."""
    (tmp_path / ".acm").mkdir()
    marker = "CLAIM_MARKER"
    learning = ("A" * 500) + marker
    (tmp_path / ".acm" / "learning.md").write_text(learning, encoding="utf-8")

    # head_budget_chars=100 — the file has no operational rules section, so the
    # entire content is the head; a 100-char budget must truncate before the marker.
    result_tight = _load_learning_context(tmp_path, head_budget_chars=100)
    assert result_tight is not None
    assert marker not in result_tight
    assert "[... truncated ...]" in result_tight

    # head_budget_chars=1000 comfortably covers the 512-char file.
    result_wide = _load_learning_context(tmp_path, head_budget_chars=1000)
    assert result_wide is not None
    assert marker in result_wide


def test_load_orient_context_rules_budget_chars_controls_truncation(tmp_path: Path) -> None:
    """learning_rules_budget_chars limits how much of the operational-rules section reaches EXAMINE."""
    (tmp_path / ".acm").mkdir()
    marker = "RULE_MARKER_BEYOND_BUDGET"
    # Padding pushes the rules section past the default 2000-char head window so the
    # head extraction (a separate budget) cannot smuggle the marker in on its own.
    padding = "Claim: " + ("x" * 50 + "\n") * 40  # ~2400 chars
    learning = (
        f"# learning\n\n{padding}\n\n"
        "## Active operational rules\n\n"
        + ("x" * 200)
        + marker
    )
    (tmp_path / ".acm" / "learning.md").write_text(learning, encoding="utf-8")

    # rules_budget_chars=50 truncates the rules section well before the marker.
    result_tight = _load_learning_context(tmp_path, rules_budget_chars=50)
    assert result_tight is not None
    assert marker not in result_tight
    assert "Active operational rules:" in result_tight

    # rules_budget_chars=10000 comfortably covers the whole rules section.
    result_wide = _load_learning_context(tmp_path, rules_budget_chars=10000)
    assert result_wide is not None
    assert marker in result_wide

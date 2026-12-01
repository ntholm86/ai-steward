"""The grant: the steward's authority, parsed from the principal's goal."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ai_steward.grant import GrantError, load_grant, parse_grant
from conftest import write_grant


def _goal(body: str) -> str:
    return f"<!-- current-goal: complete -->\n```ai-steward-grant\n{body}```\n<!-- goal-history -->\n"


_VALID = 'revision: 3\nallowed: ["src/**"]\nblocked: ["src/secret/**"]\nbudget_usd: 2\nsafe_state: Stop.\n'
_ALL = 'revision: 1\nallowed: ["**"]\nbudget_usd: 1.5\nsafe_state: Stop.\n'


def test_parse_valid_grant_and_permits(tmp_path: Path) -> None:
    grant = parse_grant(_goal(_VALID))
    assert grant.revision == 3
    assert grant.budget_usd == 2.0
    assert grant.permits(tmp_path, "src/a/b.py")
    assert not grant.permits(tmp_path, "docs/readme.md")
    assert not grant.permits(tmp_path, "src/secret/key.py")
    assert not grant.permits(tmp_path, "src/SECRET/key.py")
    assert not grant.permits(tmp_path, "../src/x.py")


@pytest.mark.parametrize(
    "path",
    [
        ".acm/goal.md",
        ".ai-steward.yaml",
        ".ACM/goal.md",           # case-insensitive filesystems
        ".ai-steward.yaml.",      # Windows drops trailing dots
        ".acm /goal.md",          # and trailing spaces
    ],
)
def test_own_memory_config_and_outside_paths_are_never_permitted(tmp_path: Path, path: str) -> None:
    grant = parse_grant(_goal(_ALL))
    assert grant.permits(tmp_path, "anything.py")
    assert not grant.permits(tmp_path, path)


@pytest.mark.skipif(os.name != "nt", reason="drive and root paths are Windows-specific")
@pytest.mark.parametrize("path", ["\\outside\\file.py", "C:/outside/file.py", "C:file.py"])
def test_rooted_or_drive_paths_are_never_permitted(tmp_path: Path, path: str) -> None:
    assert not parse_grant(_goal(_ALL)).permits(tmp_path, path)


def test_a_symlink_cannot_reach_a_protected_file(tmp_path: Path) -> None:
    (tmp_path / ".acm").mkdir()
    (tmp_path / ".acm" / "goal.md").write_text("goal")
    (tmp_path / "src").mkdir()
    try:
        os.symlink(tmp_path / ".acm", tmp_path / "src" / "mem", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    grant = parse_grant(_goal(_ALL))
    assert not grant.permits(tmp_path, "src/mem/goal.md")


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("# Goal\nno grant here\n", "no ai-steward-grant block"),
        (_goal('revision: 1\nallowed: ["**"]\nbudget_usd: 1\n'), "no safe state"),
        (_goal('revision: 1\nallowed: ["**"]\nsafe_state: Stop.\n'), "budget_usd"),
        (_goal('revision: 1\nallowed: ["**"]\nbudget_usd: 0\nsafe_state: Stop.\n'), "budget_usd"),
        (_goal(_VALID + "revoked: true\n"), "revoked"),
        (_goal(_VALID + "push: true\n"), "unknown grant fields"),
        (_goal('revision: 1\nallowed: []\nbudget_usd: 1\nsafe_state: Stop.\n'), "empty"),
        # history grants nothing, with or without the current-goal marker
        (f"# Goal\n<!-- goal-history -->\n```ai-steward-grant\n{_ALL}```\n", "no ai-steward-grant block"),
        # a commented-out or nested grant grants nothing
        (f"<!--\n```ai-steward-grant\n{_ALL}```\n-->\n", "no ai-steward-grant block"),
        (f"````markdown\n```ai-steward-grant\n{_ALL}```\n````\n", "no ai-steward-grant block"),
    ],
)
def test_invalid_grants_are_refused(text: str, why: str) -> None:
    with pytest.raises(GrantError, match=why):
        parse_grant(text)


def test_a_grant_in_history_does_not_count_twice() -> None:
    history = f"```ai-steward-grant\n{_ALL}```\n"
    assert parse_grant(_goal(_VALID) + history).revision == 3


def test_two_current_grants_are_refused() -> None:
    body = f"```ai-steward-grant\n{_VALID}```\n"
    with pytest.raises(GrantError, match="more than one"):
        parse_grant(f"<!-- current-goal: complete -->\n{body}{body}<!-- goal-history -->\n")


def test_unconfirmed_template_example_grants_nothing() -> None:
    from ai_steward.cli import _GOAL_TEMPLATE

    with pytest.raises(GrantError, match="no ai-steward-grant block"):
        parse_grant(_GOAL_TEMPLATE)


def test_load_grant_reads_the_goal(tmp_path: Path) -> None:
    with pytest.raises(GrantError, match="cannot read the goal"):
        load_grant(tmp_path)
    write_grant(tmp_path)
    assert load_grant(tmp_path).revision == 1

"""The grant: the steward's authority, parsed from the principal's goal."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ai_steward.grant import GrantError, load_grant, parse_grant
from ai_steward.grant import _server_time as _real_server_time  # before the test helper replaces it
from conftest import write_grant


def _goal(body: str) -> str:
    return f"<!-- current-goal: complete -->\n```ai-steward-grant\n{body}```\n<!-- goal-history -->\n"


_VALID = 'revision: 3\nexpires: 2999-01-01T00:00:00Z\nallowed: ["src/**"]\nblocked: ["src/secret/**"]\nbudget_usd: 2\nsafe_state: Stop.\n'
_ALL = 'revision: 1\nexpires: 2999-01-01T00:00:00Z\nallowed: ["**"]\nbudget_usd: 1.5\nsafe_state: Stop.\n'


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
        (_goal('revision: 1\nexpires: 2999-01-01T00:00:00Z\nallowed: ["**"]\nbudget_usd: 1\n'), "no safe state"),
        (_goal('revision: 1\nexpires: 2999-01-01T00:00:00Z\nallowed: ["**"]\nsafe_state: Stop.\n'), "budget_usd"),
        (_goal('revision: 1\nexpires: 2999-01-01T00:00:00Z\nallowed: ["**"]\nbudget_usd: 0\nsafe_state: Stop.\n'), "budget_usd"),
        (_goal(_VALID + "revoked: true\n"), "revoked"),
        (_goal(_VALID + "push: true\n"), "unknown grant fields"),
        (_goal('revision: 1\nexpires: 2999-01-01T00:00:00Z\nallowed: []\nbudget_usd: 1\nsafe_state: Stop.\n'), "empty"),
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


def test_a_marker_mentioned_in_prose_does_not_end_the_current_goal() -> None:
    """Only a marker on its own line counts; goals mention the markers in their text."""
    text = (
        "<!-- current-goal: complete -->\nThe history below the `<!-- goal-history -->` marker matters.\n"
        f"```ai-steward-grant\n{_ALL}```\n<!-- goal-history -->\n"
    )
    assert parse_grant(text).revision == 1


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


# ---------------------------------------------------------------------------
# Authority is time-bounded, against a clock that never runs backwards
# ---------------------------------------------------------------------------

_NO_EXPIRY = 'revision: 1\nallowed: ["**"]\nbudget_usd: 1\nsafe_state: Stop.\n'


@pytest.mark.parametrize(
    "expires",
    [
        "",
        "expires: 2999-01-01\n",
        "expires: 2999-01-01T00:00:00\n",
        "expires: soon\n",
        "expires: 9999-12-31T23:00:00-05:00\n",  # out of range in UTC: refused, not a crash
    ],
)
def test_a_grant_without_a_zoned_expiry_grants_nothing(expires: str) -> None:
    with pytest.raises(GrantError, match="expires"):
        parse_grant(_goal(_NO_EXPIRY + expires))


def test_an_expired_grant_grants_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import ai_steward.grant as grant_module

    body = _NO_EXPIRY + "expires: 2030-06-01T12:00:00+02:00\n"
    monkeypatch.setattr(grant_module, "_clock", lambda: datetime(2030, 6, 1, 9, 59, tzinfo=timezone.utc))
    assert parse_grant(_goal(body)).expires == datetime(2030, 6, 1, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(grant_module, "_clock", lambda: datetime(2030, 6, 1, 10, 0, tzinfo=timezone.utc))
    with pytest.raises(GrantError, match="expired"):
        parse_grant(_goal(body))


def test_turning_the_clock_back_does_not_revive_an_expired_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    import ai_steward.grant as grant_module

    body = _NO_EXPIRY + "expires: 2030-06-01T00:00:00Z\n"
    monkeypatch.setattr(grant_module, "_server_time", lambda: datetime(2030, 6, 2, tzinfo=timezone.utc))
    monkeypatch.setattr(grant_module, "_clock", lambda: datetime(2030, 6, 2, tzinfo=timezone.utc))
    with pytest.raises(GrantError, match="expired"):
        parse_grant(_goal(body))
    monkeypatch.setattr(grant_module, "_clock", lambda: datetime(2030, 5, 1, tzinfo=timezone.utc))
    with pytest.raises(GrantError, match="expired"):
        parse_grant(_goal(body))


def test_a_restart_with_the_clock_turned_back_does_not_revive_an_expired_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh process reads the time from the server; the local clock cannot make it earlier."""
    import ai_steward.grant as grant_module

    body = _NO_EXPIRY + "expires: 2030-06-01T00:00:00Z\n"
    monkeypatch.setattr(grant_module, "_anchor", None)  # a new process
    monkeypatch.setattr(grant_module, "_clock", lambda: datetime(2030, 5, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(grant_module, "_server_time", lambda: datetime(2030, 6, 2, tzinfo=timezone.utc))
    with pytest.raises(GrantError, match="expired"):
        parse_grant(_goal(body))


def test_a_jump_in_the_local_clock_reads_the_server_time_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sleep the monotonic clock did not count, or a changed clock, re-reads trusted time."""
    import ai_steward.grant as grant_module

    reads: list[int] = []

    def server() -> datetime:
        reads.append(1)
        return datetime(2030, 6, 2, tzinfo=timezone.utc)

    monkeypatch.setattr(grant_module, "_anchor", None)
    monkeypatch.setattr(grant_module, "_server_time", server)
    monkeypatch.setattr(grant_module, "_clock", lambda: datetime(2030, 5, 31, tzinfo=timezone.utc))
    grant_module.now()
    grant_module.now()
    assert len(reads) == 1  # steady clocks: one read per process
    monkeypatch.setattr(grant_module, "_clock", lambda: datetime(2030, 5, 1, tzinfo=timezone.utc))
    assert grant_module.now() == datetime(2030, 6, 2, tzinfo=timezone.utc)
    assert len(reads) == 2


def test_no_trusted_time_means_no_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    import ai_steward.grant as grant_module

    def unreachable() -> datetime:
        raise GrantError("no trusted time: unreachable")

    monkeypatch.setattr(grant_module, "_anchor", None)
    monkeypatch.setattr(grant_module, "_server_time", unreachable)
    with pytest.raises(GrantError, match="no trusted time"):
        parse_grant(_goal(_NO_EXPIRY + "expires: 2999-01-01T00:00:00Z\n"))


def test_the_server_date_header_is_read_even_from_an_error_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.error
    from email.message import Message

    import ai_steward.grant as grant_module

    headers = Message()
    headers["Date"] = "Mon, 02 Jun 2031 08:00:00 GMT"

    def refuse(*_a: object, **_k: object) -> None:
        raise urllib.error.HTTPError(grant_module.TIME_SOURCE, 404, "Not Found", headers, io.BytesIO())

    monkeypatch.setattr(grant_module.urllib.request, "urlopen", refuse)
    assert _real_server_time() == datetime(2031, 6, 2, 8, 0, tzinfo=timezone.utc)

    def offline(*_a: object, **_k: object) -> None:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(grant_module.urllib.request, "urlopen", offline)
    with pytest.raises(GrantError, match="no trusted time"):
        _real_server_time()

    import http.client

    def malformed(*_a: object, **_k: object) -> None:
        raise http.client.LineTooLong("header line")

    monkeypatch.setattr(grant_module.urllib.request, "urlopen", malformed)
    with pytest.raises(GrantError, match="no trusted time"):
        _real_server_time()

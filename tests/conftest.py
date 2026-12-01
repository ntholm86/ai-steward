"""Shared fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_steward import grant, memory


@pytest.fixture(autouse=True)
def _isolated_memory_registry(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the memory registry at a missing file so a developer's real one never leaks in."""
    missing = tmp_path_factory.mktemp("acm-registry") / "no-such-memories-file"
    monkeypatch.setenv("ACM_MEMORIES_FILE", str(missing))
    memory.clear_cache()
    monkeypatch.setattr(grant, "_anchor", None)  # each test starts like a fresh process
    monkeypatch.setattr(grant, "_server_time", lambda: grant._clock())  # no network; the server agrees with the clock


def write_grant(repo: Path, *, allowed: str = '["**"]', budget: str = "5.0", extra: str = "") -> Path:
    """Write a legacy ``.acm/goal.md`` whose current section holds a confirmed grant."""
    goal = repo / ".acm" / "goal.md"
    goal.parent.mkdir(parents=True, exist_ok=True)
    goal.write_text(
        "# Goal\n\n<!-- current-goal: complete -->\nImprove it.\n\n"
        "```ai-steward-grant\n"
        f"revision: 1\nallowed: {allowed}\nbudget_usd: {budget}\n"
        "expires: 2999-01-01T00:00:00Z\n"
        "safe_state: Stop before the next change.\n"
        f"{extra}"
        "```\n<!-- goal-history -->\n",
        encoding="utf-8",
    )
    return goal

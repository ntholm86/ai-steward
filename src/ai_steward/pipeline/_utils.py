"""Shared utilities for the ai-steward pipeline.

Used by multiple phases; ``ask`` is the one place a phase calls a model.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from ai_steward.memory import acm_dir, read_trail, resolve_scope, trail_exists, trail_location

_BOUNDED_GOAL_START = "<!-- current-goal: complete -->"
_BOUNDED_GOAL_END = "<!-- goal-history -->"


def _extract_bounded_goal(text: str) -> str | None:
    """Extract the bounded current mandate from a goal.md, if marked.

    When a goal contains the exact markers
    <!-- current-goal: complete --> and <!-- goal-history -->
    in that order, the content between them is the operator-confirmed current
    mandate (the skills-suite bounded-read convention). That bounded section
    is small and authoritative; the dated history below the end marker is
    provenance, not active instruction -- tail-truncation into it would
    deliver superseded sections and miss the mandate entirely.
    """
    start = text.find(_BOUNDED_GOAL_START)
    if start < 0:
        return None
    end = text.find(_BOUNDED_GOAL_END, start)
    if end < 0:
        return None
    return text[start + len(_BOUNDED_GOAL_START) : end].strip()


def _truncate_goal(text: str, char_limit: int) -> str:
    """Truncate a goal.md to char_limit, starting at the nearest section
    heading boundary so the receiving phase gets a complete, labelled section
    rather than a mid-sentence fragment.

    If the file carries the bounded-mandate markers, the bounded section is
    returned whole when it fits the budget, else head-truncated to it -- the
    mandate is the content phases must see; the history tail is not.
    """
    bounded = _extract_bounded_goal(text)
    if bounded is not None:
        if len(bounded) <= char_limit:
            return bounded
        return (
            "[... bounded current goal truncated to budget ...]\n\n"
            + bounded[:char_limit]
        )
    if len(text) <= char_limit:
        return text
    cutoff = len(text) - char_limit
    match = re.search(r"^## \d{4}-\d{2}-\d{2}", text[cutoff:], re.MULTILINE)
    tail = text[cutoff + match.start() :] if match else text[-char_limit:]
    return "[... goal.md truncated for token budget ...]\n\n" + tail


def _load_goal(repo: Path, budget_chars: int = 3000) -> str:
    """Load goal.md, truncated to budget.

    Bounded-marker files deliver the current mandate; unmarked files keep the
    historical tail + section-boundary behavior.

    A bound repository whose memory root also holds a goal.md gets both:
    the memory-wide mandate first (it outranks the repository goal),
    then the repository goal, each with half the budget.
    """
    scope = resolve_scope(repo)
    goal_file = scope.dir / "goal.md"
    repo_text = goal_file.read_text(encoding="utf-8") if goal_file.exists() else None

    memory_text: str | None = None
    if scope.bound and scope.memory_root is not None:
        memory_file = scope.memory_root / "goal.md"
        if memory_file.is_file():
            memory_text = memory_file.read_text(encoding="utf-8")

    if memory_text is None:
        if repo_text is None:
            return "[No goal.md found]"
        return _truncate_goal(repo_text, budget_chars)

    half = budget_chars // 2
    sections = [f"### Higher-scope mandate (memory):\n\n{_truncate_goal(memory_text, half)}"]
    if repo_text is not None:
        sections.append(f"### Repo-scope mandate:\n\n{_truncate_goal(repo_text, half)}")
    return "\n\n---\n\n".join(sections)


def _load_current_learning(repo: Path) -> str:
    """Load the current learning.md (the synthesis LEARN writes) if it exists."""
    learning_file = acm_dir(repo) / "learning.md"
    if not learning_file.exists():
        return "[No learning.md found]"
    return learning_file.read_text(encoding="utf-8")


def ask(client: Any, *, model: str, max_tokens: int, system: str, user: str) -> tuple[str, int, int]:
    """One model call: the reply's text and its (input, output) token counts.

    The client comes from ``anthropic_client``, so the call is AEP-captured and
    spend-guarded; errors propagate for the phase to handle.
    """
    message = client.messages.create(
        model=model, max_tokens=max_tokens, system=system,
        messages=[{"role": "user", "content": user}],
    )
    text = "".join(block.text for block in (message.content or []) if isinstance(getattr(block, "text", None), str))
    try:
        return text, int(message.usage.input_tokens), int(message.usage.output_tokens)
    except (AttributeError, TypeError, ValueError):
        return text, 0, 0


def tail(text: str, budget_chars: int) -> str:
    """The newest ``budget_chars`` of ``text``, marked when cut."""
    if len(text) > budget_chars:
        return f"[truncated to last {budget_chars} chars]\n\n" + text[-budget_chars:]
    return text


def trail_tail(repo: Path, budget_chars: int) -> str:
    """The newest part of the trail, or a note naming where it was looked for."""
    if not trail_exists(repo):
        return f"[No audit-trail.md found (checked {trail_location(repo)})]"
    return tail(read_trail(repo), budget_chars)


def markdown_block(response_text: str) -> str:
    """The content of the first fenced block (``markdown`` preferred), else the stripped text."""
    if "```markdown" in response_text:
        start = response_text.find("```markdown") + len("```markdown")
        end = response_text.find("```", start)
        if end > start:
            return response_text[start:end].strip()
    if "```" in response_text:
        start = response_text.find("```") + 3
        newline = response_text.find("\n", start)
        if newline > start:
            start = newline + 1
        end = response_text.find("```", start)
        if end > start:
            return response_text[start:end].strip()
    return response_text.strip()


def _load_learning(repo: Path, budget_chars: int = 20000) -> str:
    """Load generated/trail-markers.md — the pre-extracted [!REALIZATION]/[!REVERSAL] surface.

    trail-markers.md is the compact chronological digest of every marker across the
    full trail. It is the pre-digested pattern surface: reading it alongside
    the raw trail gives the model both the extracted conclusions and their
    original context. Budget takes the tail (newest markers last).
    """
    learning_file = acm_dir(repo) / "generated" / "trail-markers.md"
    if not learning_file.exists():
        return "[No generated/trail-markers.md found — run record.py markers --write to generate it]"
    return tail(learning_file.read_text(encoding="utf-8"), budget_chars)


def run_verify_command(cmd: str, repo: Path) -> tuple[bool, int]:
    """Run a configurable verify command. Returns (passed, count).

    If cmd is empty: returns (True, 0) — test gate is disabled.
    count is parsed from pytest-style output when available; 0 otherwise.

    Used by PRE-FLIGHT (baseline) and VERIFY (regression check).
    Tier-0: pure subprocess call, no LLM tokens.
    """
    if not cmd:
        return True, 0
    result = subprocess.run(
        shlex.split(cmd),
        cwd=repo,
        capture_output=True,
        text=True,
    )
    count = 0
    for line in result.stdout.splitlines():
        if " passed" in line:
            for part in line.split():
                if part.isdigit():
                    count = int(part)
                    break
    return result.returncode == 0, count

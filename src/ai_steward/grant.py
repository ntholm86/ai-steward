"""The steward's grant: its authority, read from the principal's confirmed goal.

The grant is one fenced block in ``goal.md`` (the bounded current section when
the goal has ``<!-- current-goal: complete -->`` / ``<!-- goal-history -->``)::

    ```ai-steward-grant
    revision: 1
    allowed: ["src/**", "tests/**"]
    blocked: []
    budget_usd: 5.0
    expires: 2026-12-31T23:59:59Z
    safe_state: Stop before the next change; finished work stays on the review branch.
    ```

The steward reads the grant but never writes it. Anything the grant does not
permit is refused by code, not by instruction: no grant, a revoked grant, a
grant without a safe state, an expired grant, or an unknown field means no
cycle runs. Expiry is checked on every read, against a clock that never runs
backwards within the process.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

from ai_steward.memory import MemoryResolutionError, acm_dir

_CURRENT = "<!-- current-goal: complete -->"
_HISTORY = "<!-- goal-history -->"
_TAG = "ai-steward-grant"
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^`\s]*)[^`]*$")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_FIELDS = {"revision", "allowed", "blocked", "budget_usd", "expires", "safe_state", "revoked"}

# The steward may never change its own memory or configuration.
_NEVER = (".acm/**", ".ai-steward.yaml")


class GrantError(RuntimeError):
    """No current grant can be established; the steward must not act."""


def _clock() -> datetime:
    return datetime.now(timezone.utc)


_latest_seen: datetime | None = None


def now() -> datetime:
    """The current UTC time, never earlier than a time already seen in this process.

    Turning the system clock back cannot revive an expired grant.
    """
    global _latest_seen
    current = _clock()
    if _latest_seen is not None and current < _latest_seen:
        current = _latest_seen
    _latest_seen = current
    return current


def _expiry(value: object) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise GrantError(f"'expires' is not an ISO 8601 time: {exc}") from exc
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise GrantError("'expires' must be a time with a time zone, e.g. 2026-12-31T23:59:59Z; authority is time-bounded")
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError) as exc:
        raise GrantError(f"'expires' is out of range: {exc}") from exc


@dataclass(frozen=True)
class Grant:
    revision: int
    allowed: tuple[str, ...]
    blocked: tuple[str, ...]
    budget_usd: float
    expires: datetime
    safe_state: str

    def permits(self, repo: Path, rel_path: str | Path) -> bool:
        """True when the grant allows changing this file in ``repo``.

        Decided on the real resolved path (symlinks followed, the filesystem's
        own spelling), which must stay inside the repository. Deny patterns
        match regardless of letter case.
        """
        raw = Path(rel_path)
        if raw.is_absolute() or raw.drive or raw.root or ".." in raw.parts:
            return False
        if any(part != part.rstrip(". ") for part in raw.parts):
            return False  # Windows silently drops trailing dots and spaces
        root = repo.resolve()
        try:
            real = (root / raw).resolve().relative_to(root)
        except (OSError, ValueError):
            return False
        lowered = Path(*(part.lower() for part in real.parts)) if real.parts else real
        if any(path_matches(lowered, p.lower()) for p in (*_NEVER, *self.blocked)):
            return False
        return any(path_matches(real, p) for p in self.allowed)


def path_matches(path: Path, pattern: str) -> bool:
    """Match a repository-relative path against a full glob (``**`` spans directories)."""
    path_parts = tuple(os.path.normcase(part) for part in path.parts)
    pattern_parts = tuple(
        os.path.normcase(part)
        for part in pattern.replace("\\", "/").strip("/").split("/")
        if part
    )

    def match(path_index: int, pattern_index: int) -> bool:
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)
        component = pattern_parts[pattern_index]
        if component == "**":
            return (
                match(path_index, pattern_index + 1)
                or path_index < len(path_parts)
                and match(path_index + 1, pattern_index)
            )
        return (
            path_index < len(path_parts)
            and fnmatchcase(path_parts[path_index], component)
            and match(path_index + 1, pattern_index + 1)
        )

    return match(0, 0)


def _marker(text: str, marker: str) -> int:
    """Offset of ``marker`` on a line of its own, or -1; a mention inside prose is not the marker."""
    m = re.search(rf"^[ \t]*{re.escape(marker)}[ \t]*$", text, re.MULTILINE)
    return m.start() if m else -1


def _current_section(text: str) -> str:
    """The current goal: everything before the history marker, from the current marker if present."""
    end = _marker(text, _HISTORY)
    if end != -1:
        text = text[:end]
    start = _marker(text, _CURRENT)
    return text[start:] if start != -1 else text


def _grant_blocks(text: str) -> list[str]:
    """Bodies of top-level ``ai-steward-grant`` fences; commented-out or nested ones grant nothing."""
    blocks: list[str] = []
    fence: str | None = None
    body: list[str] | None = None
    for line in _COMMENT.sub("", text).splitlines():
        m = _FENCE.match(line)
        if fence is None:
            if m:
                fence = m.group(1)
                body = [] if m.group(2) == _TAG else None
            continue
        if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2):
            if body is not None:
                blocks.append("\n".join(body) + "\n")
            fence, body = None, None
        elif body is not None:
            body.append(line)
    return blocks


def _patterns(data: dict, key: str, required: bool) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(p, str) and p.strip() for p in value):
        raise GrantError(f"'{key}' must be a list of path patterns")
    if required and not value:
        raise GrantError(f"'{key}' is empty; a grant names what it permits")
    return tuple(value)


def parse_grant(goal_text: str) -> Grant:
    """Parse the single grant block in the current goal, or raise :class:`GrantError`."""
    blocks = _grant_blocks(_current_section(goal_text))
    if not blocks:
        raise GrantError("the current goal has no ai-steward-grant block")
    if len(blocks) > 1:
        raise GrantError("the current goal has more than one ai-steward-grant block")
    try:
        data = yaml.safe_load(blocks[0])
    except yaml.YAMLError as exc:
        raise GrantError(f"the grant is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise GrantError("the grant must be a mapping of fields")
    unknown = sorted(set(data) - _FIELDS)
    if unknown:
        raise GrantError(f"unknown grant fields {unknown}; only the principal's known fields grant authority")
    if data.get("revoked") is True:
        raise GrantError(f"grant revision {data.get('revision')} is revoked")
    if data.get("revoked") not in (None, False):
        raise GrantError("'revoked' must be true or false")
    revision = data.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise GrantError("'revision' must be a positive integer")
    budget = data.get("budget_usd")
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget <= 0:
        raise GrantError("'budget_usd' must be a positive number; spending is authority too")
    expires = _expiry(data.get("expires"))
    if now() >= expires:
        raise GrantError(f"grant revision {revision} expired at {expires.isoformat()}")
    safe_state = data.get("safe_state")
    if not isinstance(safe_state, str) or not safe_state.strip():
        raise GrantError("no safe state is declared; no authority without one")
    return Grant(
        revision=revision,
        allowed=_patterns(data, "allowed", required=True),
        blocked=_patterns(data, "blocked", required=False),
        budget_usd=float(budget),
        expires=expires,
        safe_state=safe_state.strip(),
    )


def load_grant(repo: Path) -> Grant:
    """Read the current grant for ``repo`` from its goal, or raise :class:`GrantError`."""
    try:
        goal = acm_dir(repo) / "goal.md"
        text = goal.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, MemoryResolutionError) as exc:
        raise GrantError(f"cannot read the goal for {repo}: {exc}") from exc
    return parse_grant(text)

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
cycle runs. Expiry is checked on every read, against trusted time: the local
clock can only make a grant expire earlier, never revive it, even across a
restart (see ``now``).
"""

from __future__ import annotations

import email.utils
import http.client
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

from ai_steward.memory import GOAL_CURRENT, GOAL_HISTORY, MemoryResolutionError, acm_dir, goal_marker

_TAG = "ai-steward-grant"
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^`\s]*)[^`]*$")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_FIELDS = {"revision", "allowed", "blocked", "budget_usd", "expires", "safe_state", "revoked"}

# The steward may never change its own memory or configuration.
_NEVER = (".acm/**", ".ai-steward.yaml")


class GrantError(RuntimeError):
    """No current grant can be established; the steward must not act."""


# The service the steward already depends on; its authenticated Date header is a clock
# this machine cannot set.
TIME_SOURCE = "https://api.anthropic.com"


def _clock() -> datetime:
    return datetime.now(timezone.utc)


def _server_time() -> datetime:
    """The time stated by ``TIME_SOURCE`` over HTTPS; any failure means no trusted time."""
    request = urllib.request.Request(TIME_SOURCE, method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            stated = response.headers.get("Date")
    except urllib.error.HTTPError as exc:  # any status still carries the server's Date
        stated = exc.headers.get("Date")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise GrantError(f"no trusted time: {TIME_SOURCE} could not be reached ({exc})") from exc
    try:
        return email.utils.parsedate_to_datetime(stated).astimezone(timezone.utc)
    except (TypeError, ValueError) as exc:
        raise GrantError(f"no trusted time: {TIME_SOURCE} gave no usable Date header") from exc


_anchor: tuple[datetime, float, datetime] | None = None  # (trusted time, monotonic, local clock) at reading
_DRIFT_SECONDS = 5.0


def now() -> datetime:
    """Trusted UTC time: the later of the local clock and the anchored server time.

    The anchor is read from ``TIME_SOURCE`` once per process and advanced by the
    monotonic clock, which changes to the system clock do not move. When the
    local and monotonic clocks disagree about the time since the anchor (the
    clock was changed, or the machine slept, which some monotonic clocks do not
    count), the anchor is read again. So a clock turned back, before or after a
    restart, cannot revive an expired grant; a clock ahead only ends a grant
    early. Without the anchor there is no grant.
    """
    global _anchor
    local = _clock()
    if _anchor is not None:
        stated, at, local_at = _anchor
        elapsed = time.monotonic() - at
        if abs((local - local_at).total_seconds() - elapsed) <= _DRIFT_SECONDS:
            return max(local, stated + timedelta(seconds=elapsed))
    _anchor = (_server_time(), time.monotonic(), local)
    return max(local, _anchor[0])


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
    goal_sha256: str = ""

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


def _current_section(text: str) -> str:
    """The current goal: everything before the history marker, from the current marker if present."""
    end = goal_marker(text, GOAL_HISTORY)
    if end != -1:
        text = text[:end]
    start = goal_marker(text, GOAL_CURRENT)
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
    import dataclasses
    import hashlib
    try:
        goal = acm_dir(repo) / "goal.md"
        raw = goal.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError, MemoryResolutionError) as exc:
        raise GrantError(f"cannot read the goal for {repo}: {exc}") from exc
    return dataclasses.replace(parse_grant(text), goal_sha256=hashlib.sha256(raw).hexdigest())

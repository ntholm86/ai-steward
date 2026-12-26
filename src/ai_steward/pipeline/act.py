"""ACT phase — applies a Finding to the target repository.

One Anthropic LLM call (tier 1) via AEP.
The model receives the current file contents and the Finding, and returns
the replacement file contents verbatim.

Token tier: 1 (cheap model — claude-haiku-4-5 or equivalent).
All calls route through agent-evidence-proxy. Never call the Anthropic API directly.

See .acm/audit-trail.md (2026-06-19 V1 Pipeline Design) for the
full spec and rationale.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from anthropic import AnthropicError

from ai_steward.config import AiStewardConfig
from ai_steward.grant import GrantError, load_grant
from ai_steward.aep import anthropic_client
from ai_steward.pipeline import _prompts
from ai_steward.pipeline._types import Finding
from ai_steward.pipeline._utils import ask

if TYPE_CHECKING:
    import anthropic

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = _prompts.ACT_SYSTEM


def act(
    repo: Path,
    config: AiStewardConfig,
    finding: Finding,
    client: anthropic.Anthropic | None = None,
) -> tuple[bool, str, int, int, int]:
    """Apply *finding* to the target file.

    Args:
        repo: Repository root.
        config: Pipeline configuration.
        finding: The change to apply (produced by EXAMINE).
        client: Anthropic client. If None, creates one pointing at AEP.
                Pass a mock client in tests to avoid real API calls.

    Returns:
        ``(True, "", original_size_bytes, input_tokens, output_tokens)`` on success.
        ``(False, reason, 0, input_tokens, output_tokens)`` on any failure — file NOT modified.
        Token counts are 0 for failures that occur before the LLM call.
    """
    target = repo / finding.file
    if not target.exists():
        return False, f"target file not found: {finding.file}", 0, 0, 0
    if target.is_symlink():
        return False, f"refused: target file is a symlink: {finding.file}", 0, 0, 0

    # Pre-read authority & rollback boundary: refuse out-of-grant (including symlink
    # escapes) and untracked/dirty files BEFORE reading contents or spending LLM budget.
    try:
        pre_grant = load_grant(repo)
    except GrantError as exc:
        return False, f"refused by grant: {exc}", 0, 0, 0
    if not pre_grant.permits(repo, finding.file):
        return (
            False,
            f"refused by grant revision {pre_grant.revision}: {finding.file} is outside it",
            0,
            0,
            0,
        )
    if (repo / ".git").exists():
        import subprocess
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", finding.file],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        if tracked.returncode != 0:
            return False, f"refused: target file is not tracked by git: {finding.file}", 0, 0, 0
        dirty = subprocess.run(
            ["git", "diff", "--quiet", "HEAD", "--", finding.file],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        if dirty.returncode != 0:
            return False, f"refused: target file has uncommitted changes: {finding.file}", 0, 0, 0

    try:
        original_bytes = target.read_bytes()
    except OSError as exc:
        return False, f"could not read {finding.file}: {exc}", 0, 0, 0

    original_size = len(original_bytes)

    try:
        original_text = original_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, f"file is not UTF-8: {finding.file}", 0, 0, 0

    if client is None:
        client = anthropic_client(config.aep)

    user_message = (
        f"File: {finding.file}\n\n"
        f"Current contents:\n{original_text}\n\n"
        f"Change to make: {finding.description}\n"
        f"Details: {finding.proposed_change}\n"
        f"Rationale: {finding.rationale}\n\n"
        "Return the complete new file contents below, nothing else:"
    )

    try:
        new_content, _in_tok, _out_tok = ask(
            client, model=config.models.act, max_tokens=config.max_tokens_act,
            system=_SYSTEM_PROMPT, user=user_message,
        )
    except AnthropicError as exc:
        logger.warning("ACT LLM call failed: %s", exc)
        return False, f"LLM call failed: {exc}", 0, 0, 0

    # Strip markdown code fences if the model ignored the instruction.
    if new_content.lstrip().startswith("```"):
        lines = new_content.lstrip().splitlines()
        inner = lines[1:]
        if inner and inner[-1].strip() == "```":
            inner = inner[:-1]
        new_content = "\n".join(inner)
        if new_content and not new_content.endswith("\n"):
            new_content += "\n"

    if not new_content.strip():
        return False, "model returned empty content", 0, _in_tok, _out_tok

    # Ensure the file ends with a newline — models sometimes strip it.
    if not new_content.endswith("\n"):
        new_content += "\n"

    # The write boundary: re-read the grant now, so a revocation or narrowing
    # made while the model was working is honored before anything changes.
    try:
        grant = load_grant(repo)
    except GrantError as exc:
        return False, f"refused by grant: {exc}", 0, _in_tok, _out_tok
    if not grant.permits(repo, finding.file):
        return (
            False,
            f"refused by grant revision {grant.revision}: {finding.file} is outside it",
            0,
            _in_tok,
            _out_tok,
        )

    try:
        target.write_text(new_content, encoding="utf-8")
    except OSError as exc:
        return False, f"could not write {finding.file}: {exc}", 0, _in_tok, _out_tok

    return True, "", original_size, _in_tok, _out_tok

"""LEARN phase — arc-level reading of the improvement trail.

Reads the full trail, forms arc-claims, and appends one dated addendum to
learning.md (the Learn contract: earlier learning is never rewritten).
This is the robot's equivalent of the human-driven Learn skill.

Token tier: 2 (needs large context for full trail reading).
All calls route through agent-evidence-proxy. Never call the Anthropic API directly.

Triggers:
- After N successful cycles (configurable: learn_interval)
- After NOTHING FOUND (before declaring convergence)
- After VERIFY FAILED (something went wrong, reassess)
- Manual via `ai-steward learn` command

Called from cli.py multi-cycle mode, not from single-cycle run().
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from ai_steward.config import AiStewardConfig
from ai_steward.harness import anthropic_client
from ai_steward.memory import acm_dir, last_trail_entry, read_trail, trail_exists, trail_location
from ai_steward.pipeline import _prompts
from ai_steward.pipeline._utils import _load_current_learning, _load_goal, _load_learning

if TYPE_CHECKING:
    import anthropic

logger = logging.getLogger(__name__)


def _load_audit_trail(repo: Path, budget_chars: int = 50000) -> str:
    """Load the full audit trail (audit-trail.md and bound records/), truncated to budget if necessary."""
    if not trail_exists(repo):
        return f"[No audit-trail.md found (checked {trail_location(repo)})]"
    content = read_trail(repo)
    if len(content) > budget_chars:
        # Take the most recent entries (end of file)
        return f"[truncated to last {budget_chars} chars]\n\n" + content[-budget_chars:]
    return content


def _extract_learning_content(response_text: str) -> str:
    """Extract the learning.md content from the model's response.

    The model is instructed to return only markdown in a code fence.
    Extract it; fall back to raw response if no fence found.
    """
    # Look for markdown code fence
    if "```markdown" in response_text:
        start = response_text.find("```markdown") + len("```markdown")
        end = response_text.find("```", start)
        if end > start:
            return response_text[start:end].strip()

    # Look for generic code fence
    if "```" in response_text:
        start = response_text.find("```") + 3
        # Skip language tag if present
        newline = response_text.find("\n", start)
        if newline > start:
            start = newline + 1
        end = response_text.find("```", start)
        if end > start:
            return response_text[start:end].strip()

    # No fence found — use raw response
    return response_text.strip()


def learn(
    repo: Path,
    config: AiStewardConfig,
    trigger: str,
    client: "anthropic.Anthropic | None" = None,
) -> tuple[str, int, int]:
    """Run the LEARN phase — arc-level trail reading.

    Args:
        repo: Repository root.
        config: Pipeline configuration.
        trigger: What triggered this learn (e.g., "nothing_found", "interval_5", "manual").
        client: Anthropic client (injected for testing).

    Returns:
        (learning_content, input_tokens, output_tokens)
        learning_content is the new content for learning.md in the memory scope
    """
    logger.info("LEARN phase starting (trigger: %s)", trigger)

    if client is None:
        client = anthropic_client(config.harness)

    # Build context
    goal = _load_goal(repo, config.goal_budget_chars)
    audit_trail = _load_audit_trail(repo, config.learn_trail_budget_chars)
    current_learning = _load_current_learning(repo)
    learning = _load_learning(repo)
    today = date.today().isoformat()

    user_content = f"""## Goal (operator-held)

{goal}

---

## Current learning.md

{current_learning}

---

## Learning surface (pre-extracted [!REALIZATION]/[!REVERSAL] markers)

{learning}

---

## Full audit-trail.md

{audit_trail}

---

Today's date: {today}
Trigger: {trigger}
Target name: {repo.name}
"""

    logger.debug("LEARN user content length: %d chars", len(user_content))

    model = config.models.learn or config.models.analyze
    message = client.messages.create(
        model=model,
        max_tokens=config.max_tokens_learn,
        system=_prompts.LEARN_SYSTEM,
        messages=[{"role": "user", "content": user_content}],
    )

    block = message.content[0] if message.content else None
    response_text = getattr(block, "text", "") or "" if block else ""
    learning_content = _extract_learning_content(response_text)

    # Extract token counts
    input_tokens = getattr(message.usage, "input_tokens", 0)
    output_tokens = getattr(message.usage, "output_tokens", 0)

    logger.info(
        "LEARN complete: %d input tokens, %d output tokens",
        input_tokens,
        output_tokens,
    )

    return learning_content, input_tokens, output_tokens


def write_learning(repo: Path, content: str, trigger: str = "manual") -> Path:
    """Append one dated LEARN addendum to learning.md; never rewrite what is there.

    Learning written by people, by Agent Cognition Skills' Learn or by earlier
    runs is kept byte for byte: the Learn contract changes the file by small
    sourced items. The heading, including the last trail entry this reading
    covers, is written by code, not by the model.
    """
    memory_dir = acm_dir(repo)
    memory_dir.mkdir(parents=True, exist_ok=True)
    learning_file = memory_dir / "learning.md"

    heading = (
        f"## LEARN addendum — {date.today().isoformat()} "
        f"(trigger: {trigger}; trail through {last_trail_entry(repo)})"
    )
    existing = learning_file.read_bytes() if learning_file.exists() else b""
    eol = "\r\n" if b"\r\n" in existing else "\n"
    addendum = f"\n{heading}\n\n{content.strip()}\n".replace("\n", eol)
    if not existing.strip():
        learning_file.write_bytes(f"# learning.md — {repo.name}{eol}{addendum}".encode("utf-8"))
    else:
        lead = b"" if existing.endswith(b"\n") else eol.encode()
        with learning_file.open("ab") as fh:  # append only: earlier text is never rewritten
            fh.write(lead + addendum.encode("utf-8"))

    logger.info("Appended a LEARN addendum to %s (%d chars)", learning_file, len(content))
    return learning_file

"""PROPOSE GOAL phase — silence classification and goal revision.

When the loop converges (EXAMINE returns NOTHING FOUND for N consecutive cycles),
PROPOSE GOAL reads the goal, learning, and recent trail to classify the
silence: ACHIEVED, STALE, STUCK, or PREMATURE. It then produces a proposal
written to goal_proposal.md (memory scope: .acm/ legacy, or the bound scope dir) for operator review.

This is the robot's structural equivalent of the human noticing "this goal is
done, time to move on" or "the approach is exhausted."

Token tier: 2 (needs goal + learning + recent trail context).
All calls route through agent-evidence-proxy. Never call the Anthropic API directly.

Triggers:
- Convergence signal in run-loop (2 consecutive NOTHING FOUND)
- Manual via future `ai-steward propose_goal` command

Called from cli.py run-loop, not from single-cycle run().
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from ai_steward.config import AiStewardConfig
from ai_steward.aep import anthropic_client
from ai_steward.memory import acm_dir
from ai_steward.pipeline import _prompts
from ai_steward.pipeline._utils import _load_current_learning, _load_goal, _load_learning, ask, markdown_block, trail_tail

if TYPE_CHECKING:
    import anthropic

logger = logging.getLogger(__name__)

_RECENT_TRAIL_BUDGET = 15000  # chars of recent trail entries delivered to PROPOSE GOAL


def _load_recent_trail(repo: Path, budget_chars: int = _RECENT_TRAIL_BUDGET) -> str:
    """The most recent trail entries: they show the convergence pattern."""
    return trail_tail(repo, budget_chars)




def propose_goal(
    repo: Path,
    config: AiStewardConfig,
    trigger: str = "convergence",
    client: "anthropic.Anthropic | None" = None,
) -> tuple[str, int, int]:
    """Run the PROPOSE GOAL phase — classify convergence and propose next goal.

    Args:
        repo: Repository root.
        config: Pipeline configuration.
        trigger: What triggered this propose_goal call (e.g., "nothing_found_streak_2").
        client: Anthropic client (injected for testing).

    Returns:
        (proposal_content, input_tokens, output_tokens)
        proposal_content is the new content for goal_proposal.md in the memory scope
    """
    logger.info("PROPOSE GOAL phase starting (trigger: %s)", trigger)

    if client is None:
        client = anthropic_client(config.aep)

    goal = _load_goal(repo, config.goal_budget_chars)
    current_learning = _load_current_learning(repo)
    markers = _load_learning(repo)
    recent_trail = _load_recent_trail(repo)
    today = date.today().isoformat()

    user_content = f"""## Goal (operator-held)

{goal}

---

## Current learning.md

{current_learning}

---

## Learning surface (pre-extracted [!REALIZATION]/[!REVERSAL] markers)

{markers}

---

## Recent audit trail (most recent entries)

{recent_trail}

---

Today's date: {today}
Trigger: {trigger}
Target name: {repo.name}
"""

    logger.debug("PROPOSE GOAL user content length: %d chars", len(user_content))

    response_text, input_tokens, output_tokens = ask(
        client, model=config.models.learn or config.models.analyze, max_tokens=config.max_tokens_propose_goal,
        system=_prompts.PROPOSE_GOAL_SYSTEM, user=user_content,
    )
    proposal_content = markdown_block(response_text)

    logger.info(
        "PROPOSE GOAL complete: %d in / %d out tokens", input_tokens, output_tokens
    )
    return proposal_content, input_tokens, output_tokens


def write_proposal(repo: Path, content: str) -> Path:
    """Write propose_goal proposal to goal_proposal.md in the memory scope.

    Overwrites any previous proposal — the current proposal is always the
    most recent convergence assessment. History lives in the audit trail.
    """
    memory_dir = acm_dir(repo)
    memory_dir.mkdir(parents=True, exist_ok=True)
    proposal_path = memory_dir / "goal_proposal.md"
    proposal_path.write_text(content + "\n", encoding="utf-8")
    logger.info("PROPOSE GOAL proposal written to %s", proposal_path)
    return proposal_path

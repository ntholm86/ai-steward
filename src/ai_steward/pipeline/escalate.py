"""ESCALATE phase — failure pattern classification and operator escalation.

When the loop records N consecutive failure cycles (VERIFY FAILED or ACT FAILED),
ESCALATE reads the goal and recent trail to classify the failure pattern:
TOOLING_BROKEN, PIPELINE_BOTTLENECK, GOAL_UNREACHABLE, or CONTEXT_INSUFFICIENT.
It writes escalate_report.md (memory scope: .acm/ legacy, or the bound scope dir) for operator review and the loop stops cleanly.

This is the robot's structural equivalent of recognising "I keep failing for the same
reason — a human needs to make a decision I can't."

Token tier: 1 (focused failure context, no learning needed — recent trail has the
evidence; learning adds no cognitive yield for concrete failure diagnosis).
All calls route through agent-evidence-proxy. Never call the Anthropic API directly.

Triggers:
- Failure streak in run-loop (N consecutive VERIFY FAILED or ACT FAILED)
- Manual via future `ai-steward escalate` command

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
from ai_steward.pipeline._utils import _load_goal, ask, markdown_block, trail_tail

if TYPE_CHECKING:
    import anthropic

logger = logging.getLogger(__name__)

_FAILURE_TRAIL_BUDGET = 8000  # chars — smaller than PROPOSE GOAL; failure messages are dense, not long


def _load_failure_context(repo: Path, budget_chars: int = _FAILURE_TRAIL_BUDGET) -> str:
    """The most recent trail entries: the failure streak is in recent history."""
    return trail_tail(repo, budget_chars)




def escalate(
    repo: Path,
    config: AiStewardConfig,
    trigger: str = "failure_streak",
    current_error: str = "",
    client: "anthropic.Anthropic | None" = None,
) -> tuple[str, int, int]:
    """Run the ESCALATE phase — classify the failure pattern and escalate to operator.

    Args:
        repo: Repository root.
        config: Pipeline configuration.
        trigger: What triggered this call (e.g., "failure_streak_3").
        current_error: Most recent error message from the failing cycle.
        client: Anthropic client (injected for testing).

    Returns:
        (report_content, input_tokens, output_tokens)
        report_content is the new content for escalate_report.md in the memory scope
    """
    logger.info("ESCALATE phase starting (trigger: %s)", trigger)

    if client is None:
        client = anthropic_client(config.aep)

    goal = _load_goal(repo, config.goal_budget_chars)
    failure_context = _load_failure_context(repo)
    today = date.today().isoformat()

    user_content = f"""## Goal (operator-held)

{goal}

## Recent trail (last {_FAILURE_TRAIL_BUDGET} chars — look for the failure pattern)

{failure_context}

## Current error (most recent failure)

{current_error or "[No error message provided]"}

## Your task

Today is {today}. Trigger: {trigger}.
Classify the failure pattern and produce an escalation report for the operator.
"""

    raw, in_tok, out_tok = ask(
        client, model=config.models.learn or config.models.analyze, max_tokens=config.max_tokens_escalate,
        system=_prompts.ESCALATE_SYSTEM, user=user_content,
    )
    report_content = markdown_block(raw)
    return report_content, in_tok, out_tok


def write_report(repo: Path, content: str) -> Path:
    """Write the escalation report to escalate_report.md in the memory scope.

    Overwrites any previous report — current assessment supersedes old ones.
    History of failures lives in the audit trail (append-only).
    """
    memory_dir = acm_dir(repo)
    memory_dir.mkdir(parents=True, exist_ok=True)
    report_path = memory_dir / "escalate_report.md"
    report_path.write_text(content, encoding="utf-8")
    logger.info("Escalation report written to %s", report_path)
    return report_path

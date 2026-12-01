"""RECORD phase — tier 0, no LLM call.

Appends an audit trail entry to <target_repo>/.acm/audit-trail.md
(legacy), or creates a new records/ file in the bound memory scope,
and stages the changed file (git add) for operator review.

Called after VERIFY has confirmed the change is safe to stage.
The operator reviews the staged diff and commits or discards.

See .acm/audit-trail.md (2026-06-19 V1 Pipeline Design) for the
full spec and rationale.
"""

from __future__ import annotations

import logging
import re
import subprocess
from datetime import date
from pathlib import Path

from ai_steward.config import AiStewardConfig
from ai_steward.memory import write_trail_entry
from ai_steward.pricing import FALLBACK_PRICING, MODEL_PRICING, cost_per_token
from ai_steward.pipeline._types import Finding, Redesign, Silence

logger = logging.getLogger(__name__)

_MODEL_PRICING = MODEL_PRICING
_FALLBACK_PRICING = FALLBACK_PRICING


def _model_cost_per_token(model: str) -> tuple[float, float]:
    """Estimated (input, output) USD per token; unknown models use the haiku baseline."""
    return cost_per_token(model)


def _estimate_cycle_cost(config: AiStewardConfig, finding: Finding) -> float:
    """Estimate total cycle cost using model-appropriate pricing.

    Covers all three LLM phases: EXAMINE, ACT, and REFLECT.
    REFLECT uses models.analyze (same model as EXAMINE).
    """
    examine_in, examine_out = _model_cost_per_token(config.models.analyze)
    impl_in, impl_out = _model_cost_per_token(config.models.act)
    return (
        finding.input_tokens * examine_in
        + finding.output_tokens * examine_out
        + finding.act_input_tokens * impl_in
        + finding.act_output_tokens * impl_out
        + finding.reflect_input_tokens * examine_in   # REFLECT uses models.analyze
        + finding.reflect_output_tokens * examine_out
    )


def record(
    repo: Path,
    config: AiStewardConfig,
    finding: Finding,
    diff: str,
    harness_session_paths: list[str] | None = None,
) -> str:
    """Append a trail entry and stage the changed file.

    Args:
        repo: Repository root.
        config: Pipeline configuration — used for model-appropriate cost estimation.
        finding: The change that was applied by ACT.
        diff: Output of ``git diff HEAD -- <file>`` captured before staging.
        harness_session_paths: Repo-relative paths to all harness session files
            created during this pipeline run (EXAMINE + ACT + REFLECT), or
            None / empty when the harness was not running.

    Returns:
        The trail entry string that was appended.
    """
    cycle_cost_usd = _estimate_cycle_cost(config, finding)
    entry = _build_entry(finding, diff, harness_session_paths, cycle_cost_usd=cycle_cost_usd)
    write_trail_entry(
        repo, entry, _trail_slug(finding), authority=_authority(finding), evidence=tuple(harness_session_paths or ())
    )
    _stage_file(repo, finding.file)
    return entry


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _build_entry(
    finding: Finding,
    diff: str,
    harness_session_paths: list[str] | None = None,
    cycle_cost_usd: float = 0.0,
) -> str:
    """Build a structured trail entry from a Finding.

    The format is intentional and stable — do not refactor to add structural
    placeholders. In particular:

    - ``[!REVERSAL]`` must NEVER appear as a placeholder in this output.
      It belongs in audit-trail.md only when an operator appends it after a
      prediction is demonstrably wrong. The pipeline does not emit it.
    - The sections (DECISION, Prediction, Lenses, Blind spot, Tokens, Diff)
      are already the canonical improve-skill entry format. No restructuring
      is needed.

    See ``.acm/goal.md`` (Canonical trail entry format) for the
    authoritative spec.
    """
    today = date.today().isoformat()
    cycle_cost = cycle_cost_usd
    if harness_session_paths:
        session_line = ", ".join(f"`{p}`" for p in harness_session_paths)
    else:
        session_line = "not captured (harness not running or no calls made)"
    return (
        f"\n---\n\n"
        f"## {today} \u2014 ai-steward: {finding.description}\n\n"
        f"**[!DECISION]** Proposed: {finding.description}  \n"
        f"*Rationale:* {finding.rationale}  \n"
        f"*Risk:* {finding.risk}\n\n"
        f"**Prediction:** {finding.prediction or finding.proposed_change}  \n\n"
        f"**Lenses applied:**\n"
        + (
            finding.examination_summary + "\n\n"
            if finding.examination_summary
            else (
                f"- *Operator\u2019s Intent:* Operator goal (`.acm/goal.md`) "
                f"loaded \u2014 improvement selected against stated direction.\n"
                f"- *Code examination:* Repository files within scope scanned for structural improvements.\n\n"
            )
        )
        + f"**Blind spot:** {finding.blind_spot or 'Not identified for this run.'}\n\n"
        + (
            f"**Reflection:**\n{finding.reflection}\n\n"
            if finding.reflection
            else ""
        )
        + (f"**Completes:** `{finding.checkpoint}`  \n" if finding.checkpoint else "")
        + f"**File:** `{finding.file}`  \n"
        f"**Authority:** grant revision {finding.grant_revision if finding.grant_revision is not None else 'unknown'}  \n"
        f"**Tokens:** "
        f"EXAMINE {finding.input_tokens}/{finding.output_tokens} "
        f"\u2014 ACT {finding.act_input_tokens}/{finding.act_output_tokens} "
        f"\u2014 REFLECT {finding.reflect_input_tokens}/{finding.reflect_output_tokens} "
        f"\u2014 cycle est. ${cycle_cost:.5f} USD  \n"
        f"**Harness sessions:** {session_line}  \n\n"
        f"**Diff:**\n```diff\n{diff}\n```\n\n"
        f"*Staged for operator review. Not committed.*\n"
    )


def record_examination(
    repo: Path,
    outcome: Silence | Redesign,
    grant_revision: int | None,
    harness_session_paths: list[str] | None = None,
) -> str:
    """Record a bounded silence or a redesign argument; both are outcomes the trail must show."""
    today = date.today().isoformat()
    if isinstance(outcome, Silence):
        slug = "ai-steward-silence"
        entry = (
            f"\n---\n\n## {today} \u2014 ai-steward: silence\n\n"
            f"**Silence** on {outcome.bar} for {outcome.surfaces}. "
            f"Bars not tested: {outcome.not_tested}.\n"
        )
    else:
        slug = "ai-steward-redesign"
        entry = (
            f"\n---\n\n## {today} \u2014 ai-steward: redesign argued\n\n"
            "**[!DECISION]** Redesign argued, not acted on: the principal decides.\n\n"
            f"**Argument:** {outcome.argument}\n\n"
            f"**Sketch:** {outcome.sketch or 'not given'}\n\n"
            f"**Cost:** {outcome.cost or 'not given'}\n"
        )
    authority = f"grant revision {grant_revision}" if grant_revision is not None else "unresolved"
    write_trail_entry(repo, entry, slug, authority=authority, evidence=tuple(harness_session_paths or ()))
    return entry


def _authority(finding: Finding) -> str:
    return f"grant revision {finding.grant_revision}" if finding.grant_revision is not None else "unresolved"


def record_checkpoint(repo: Path, finding: Finding) -> str:
    """Write the steward's account before ACT; returns the name later records cite.

    A crash, refusal or failed check after this point still leaves the intent and
    the prediction in memory.
    """
    heading = f"{date.today().isoformat()} \u2014 ai-steward checkpoint: {finding.description}"
    entry = (
        f"\n---\n\n## {heading}\n\n"
        f"**Intent:** {finding.rationale}\n\n"
        f"**[!DECISION]** {finding.proposed_change or finding.description}\n\n"
        f"**Prediction:** {finding.prediction or 'not stated'}\n\n"
        f"**Risk:** {finding.risk}\n\n"
        f"**File:** `{finding.file}`\n\n"
        "*Written before ACT. A completion or a stop record follows; if neither does, the cycle was interrupted.*\n"
    )
    target = write_trail_entry(repo, entry, f"{_trail_slug(finding)}-checkpoint", authority=_authority(finding))
    return target.stem if target.parent.name == "records" else heading


def record_stop(repo: Path, finding: Finding, status: str, reason: str) -> str:
    """Close a checkpoint whose cycle stopped before staging a change."""
    entry = (
        f"\n---\n\n## {date.today().isoformat()} \u2014 ai-steward stopped: {finding.description}\n\n"
        f"**Stopped** ({status}): {reason}\n\n"
        f"**Completes:** `{finding.checkpoint}`\n\n"
        "*No change staged; the safe state holds.*\n"
    )
    write_trail_entry(repo, entry, f"{_trail_slug(finding)}-stopped", authority=_authority(finding))
    return entry


def _trail_slug(finding: Finding) -> str:
    """Slug for a bound-mode record file name: ``ai-steward-`` + the finding description."""
    description = re.sub(r"[^a-z0-9]+", "-", finding.description.lower()).strip("-")[:40].strip("-")
    return f"ai-steward-{description}" if description else "ai-steward"


def _stage_file(repo: Path, rel_path: str) -> None:
    """Stage the changed file. Silent on failure — operator will notice on review."""
    subprocess.run(
        ["git", "add", "--", rel_path],
        cwd=repo,
        capture_output=True,
    )

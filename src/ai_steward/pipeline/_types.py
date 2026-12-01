"""Shared data types for the ai-steward pipeline phases.

Defining these here breaks the circular import that would otherwise exist
between loop.py (orchestrator) and the phase modules (scan, implement,
record), all of which need Finding as an input or output type.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass
class Finding:
    """Output of the SCAN phase: one improvement worth making."""

    file: str
    description: str
    proposed_change: str
    rationale: str
    risk: Literal["low", "medium", "high"]
    input_tokens: int = 0
    output_tokens: int = 0
    impl_input_tokens: int = 0
    impl_output_tokens: int = 0
    blind_spot: str = ""
    prediction: str = ""
    examination_summary: str = ""
    reflection: str = ""
    reflect_input_tokens: int = 0
    reflect_output_tokens: int = 0
    grant_revision: int | None = None  # the principal's grant revision that authorized this cycle


@dataclass
class LoopResult:
    """Outcome of one complete pipeline cycle."""

    status: Literal["proposed", "verify_failed", "nothing_found", "preflight_failed", "implement_failed", "budget_exhausted"]
    finding: Finding | None
    diff: str | None
    acm_entry: str
    preflight_failure: str | None = None
    harness_session_paths: list[str] | None = None
    cycle_cost_usd: float = 0.0  # estimated LLM cost; 0 when finding is None (nothing_found)

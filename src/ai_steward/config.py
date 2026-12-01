"""Configuration schema for ai-steward.

Every design decision lives here in code:
- Which model family handles which pipeline phase (model-family independence principle)
- agent-evidence-proxy integration contract (all LLM calls route through the proxy)
- Scope enforcement (allowed/blocked file globs)
- Safety budget (iteration cap and cost cap)
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

# Keys renamed to the ACS vocabulary (2026-12-01); an old key fails loudly, never silently.
_REMOVED_KEYS = {
    "input_cost_per_million_tokens": "removed; prices come from the per-model table in ai_steward/pricing.py",
    "output_cost_per_million_tokens": "removed; prices come from the per-model table in ai_steward/pricing.py",
}
_RENAMED_KEYS = {
    "harness": "aep",
    "reorient_interval": "learn_interval",
    "reorient_trail_budget_chars": "learn_trail_budget_chars",
    "orient_head_budget_chars": "learning_head_budget_chars",
    "orient_rules_budget_chars": "learning_rules_budget_chars",
    "max_tokens_scan": "max_tokens_examine",
    "max_tokens_implement": "max_tokens_act",
    "max_tokens_reorient": "max_tokens_learn",
    "max_tokens_graduate": "max_tokens_propose_goal",
}
_RENAMED_MODELS = {"implement": "act", "reorient": "learn"}


def _refuse_renamed(data: Any, renamed: dict[str, str], where: str) -> Any:
    if isinstance(data, dict):
        old = [k for k in renamed if k in data]
        if old:
            raise ValueError(
                "; ".join(f"{where}{k} was renamed to {where}{renamed[k]}" for k in old)
                + " (ACS vocabulary)"
            )
    return data

# Known lens names for the EXAMINE phase.
# Built-in lenses correspond to Steps 1–2 in the system prompt; extended lenses
# are injected between Step 2 and Step 3 by _build_system_prompt() in examine.py.
_KNOWN_EXAMINE_LENSES: frozenset[str] = frozenset({
    "mandate", "examination",          # built-in
    "security", "overburden", "performance", "waste",  # extended
})

# Known lens names for the REFLECT phase.
# Built-in lenses correspond to the three numbered reflection items;
# extended lenses are injected after item 3 by _build_reflect_system_prompt().
_KNOWN_REFLECT_LENSES: frozenset[str] = frozenset({
    "prediction", "model_claim", "blind_spot",          # built-in
    "security", "overburden", "performance", "waste",  # extended
})


class AepConfig(BaseModel):
    """Connection config for agent-evidence-proxy (port 8474 by default)."""

    model_config = ConfigDict(extra="forbid")

    endpoint: str = "http://localhost:8474"

    @field_validator("endpoint")
    @classmethod
    def no_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")


class ModelAssignment(BaseModel):
    """Which model/provider handles which pipeline phase.

    Specify as provider-native model identifiers — agent-evidence-proxy routes them to the
    correct backend based on the endpoint path chosen by the execution layer.

    V1 (single-model): assign the same model to all phases. This is valid and expected.
    The token-efficiency constraint (goal 2026-06-19) means V1 uses only tier 0/1
    reasoning; a single cheap model (e.g. claude-haiku-4-5) across all phases is correct.

        analyze: "claude-haiku-4-5"
        propose: "claude-haiku-4-5"
        act: "claude-haiku-4-5"
        verify: "claude-haiku-4-5"
        judge: "claude-haiku-4-5"
        reflect: "claude-haiku-4-5"

    V2 (model-family independence): PROPOSE and VERIFY use different families so the
    judge cannot share the proposer's blind spots. JUDGE should use a third family.
    REFLECT uses a cheaper model (e.g. haiku) because reflection quality matters less
    than proposal quality.

        analyze: "claude-haiku-4-5"      # fast, cheap analysis
        propose: "claude-opus-4-5"        # high-quality proposal
        act: "claude-sonnet-4-5"    # balanced implementation
        verify: "gpt-4o"                  # adversarial — different family from propose
        judge: "gemini-2.5-pro"           # third-family gate
        reflect: "claude-haiku-4-5"       # cheap reflection (quality matters less)
    """

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def refuse_renamed(cls, data: Any) -> Any:
        return _refuse_renamed(data, _RENAMED_MODELS, "models.")

    analyze: str
    propose: str
    act: str
    verify: str
    judge: str
    reflect: str | None = None  # defaults to analyze for backward compatibility
    learn: str | None = None  # defaults to analyze for backward compatibility


class ScopeConfig(BaseModel):
    """Controls which files the execution layer may read and write."""

    model_config = ConfigDict(extra="forbid")

    allowed: list[str] = []  # glob patterns; empty means all files
    blocked: list[str] = []  # glob patterns; always applied after allowed


class AiStewardConfig(BaseModel):
    """Top-level configuration loaded from .ai-steward.yaml in the target repo.

    Unknown keys are refused, so a mistyped or renamed key never silently falls
    back to a default.
    """

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def refuse_renamed(cls, data: Any) -> Any:
        if isinstance(data, dict):
            removed = [k for k in _REMOVED_KEYS if k in data]
            if removed:
                raise ValueError(f"{', '.join(removed)}: {_REMOVED_KEYS[removed[0]]}")
        return _refuse_renamed(data, _RENAMED_KEYS, "")

    repo: Path
    aep: AepConfig = AepConfig()
    models: ModelAssignment
    scope: ScopeConfig = ScopeConfig()
    lenses: list[str] = ['mandate', 'examination']
    reflect_lenses: list[str] = ["prediction", "model_claim", "blind_spot"]  # lenses applied in REFLECT phase; default mirrors current three-item structure
    max_iterations: int = 10
    budget_usd: float = 5.0
    max_tokens_examine: int = 4096     # EXAMINE phase token budget; 1024 was too small for 5-step reasoning
    max_tokens_act: int = 4096  # ACT phase token budget for full file rewrites
    max_tokens_reflect: int = 400   # REFLECT phase token budget for post-implementation reasoning
    max_tokens_learn: int = 8192  # LEARN phase token budget — needs large context for full trail
    max_tokens_propose_goal: int = 4096  # PROPOSE GOAL phase token budget — classification + proposal
    max_tokens_escalate: int = 2048  # ESCALATE phase token budget — focused failure diagnosis
    escalate_streak: int = 3  # auto-ESCALATE after N consecutive failures (0 disables)
    learn_interval: int = 5  # auto-trigger LEARN every N successful cycles (0 disables)
    learn_trail_budget_chars: int = 50000  # character budget for audit-trail.md in LEARN context
    learning_budget_chars: int = 5000  # character budget for generated/trail-markers.md in EXAMINE orient context (tail-first)
    learning_head_budget_chars: int = 2000  # character budget for learning.md arc-claims head in EXAMINE context
    learning_rules_budget_chars: int = 3000  # character budget for the "Active operational rules" section in EXAMINE context
    acm_scope_depth: int = 4  # how many parent .acm/ directories to consult (org/workspace/team hierarchies)
    goal_budget_chars: int = 3000  # total character budget for goal.md excerpts in EXAMINE context
    binary_heuristic_bytes: int = 8192  # first N bytes inspected for NUL byte (binary file detection)
    default_skip_dirs: list[str] = [  # directories skipped when scope.allowed is empty
        ".acm", ".git",
        "__pycache__", ".mypy_cache", ".pytest_cache",
        "node_modules", ".venv", "venv", ".tox",
    ]
    sandbox: str = "docker"  # "docker" | "local"
    allow_dirty: bool = False  # skip the clean-tree gate (operator opt-in)
    review_branch: bool = True  # run-loop: commit proposals to a per-run review branch so cycles don't halt on a dirty tree; operator reviews the batch, main untouched
    verify_command: str = "python -m pytest --tb=no -q"  # empty string disables the test gate

    @field_validator("lenses")
    @classmethod
    def lenses_known_names(cls, v: list[str]) -> list[str]:
        unknown = [ln for ln in v if ln not in _KNOWN_EXAMINE_LENSES]
        if unknown:
            warnings.warn(
                f"Unknown lenses will be silently ignored by EXAMINE: {unknown}. "
                f"Known lenses: {sorted(_KNOWN_EXAMINE_LENSES)}",
                UserWarning,
                stacklevel=2,
            )
        return v

    @field_validator("reflect_lenses")
    @classmethod
    def reflect_lenses_known_names(cls, v: list[str]) -> list[str]:
        unknown = [ln for ln in v if ln not in _KNOWN_REFLECT_LENSES]
        if unknown:
            warnings.warn(
                f"Unknown reflect_lenses will be silently ignored by REFLECT: {unknown}. "
                f"Known reflect_lenses: {sorted(_KNOWN_REFLECT_LENSES)}",
                UserWarning,
                stacklevel=2,
            )
        return v

    @field_validator("repo")
    @classmethod
    def repo_must_exist(cls, v: Path) -> Path:
        if not v.exists():
            raise ValueError(f"repo path does not exist: {v}")
        return v.resolve()

    @field_validator("sandbox")
    @classmethod
    def valid_sandbox(cls, v: str) -> str:
        if v not in ("docker", "local"):
            raise ValueError(f"sandbox must be 'docker' or 'local', got: {v!r}")
        return v

    @model_validator(mode="after")
    def default_optional_models(self) -> "AiStewardConfig":
        """Default optional model fields to analyze for backward compatibility."""
        if self.models.reflect is None:
            self.models.reflect = self.models.analyze
        if self.models.learn is None:
            self.models.learn = self.models.analyze
        return self

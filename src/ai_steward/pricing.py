"""Model pricing, used to estimate and to bound spending.

Source: https://platform.claude.com/docs/en/about-claude/pricing (checked
2026-12-01) — update when pricing changes.
Keys are base model names without date suffixes; lookups match by prefix so
date-versioned IDs (e.g. ``claude-haiku-4-5-20251001``) resolve to their tier.
"""

from __future__ import annotations

MODEL_PRICING: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5":   (1.00 / 1_000_000,  5.00 / 1_000_000),
    "claude-sonnet-4-5":  (3.00 / 1_000_000, 15.00 / 1_000_000),
    "claude-sonnet-4-6":  (3.00 / 1_000_000, 15.00 / 1_000_000),
    "claude-opus-4-5":    (5.00 / 1_000_000, 25.00 / 1_000_000),
}
# Estimates fall back to the cheap baseline; a hard limit must assume the dearest tier.
FALLBACK_PRICING: tuple[float, float] = (1.00 / 1_000_000, 5.00 / 1_000_000)
# The dearest published base price (2026-12-01), including models not listed above.
CEILING_PRICING: tuple[float, float] = (10.00 / 1_000_000, 50.00 / 1_000_000)
# A 1-hour cache write costs twice the base input price; bound every input token by it.
CACHE_WRITE_MULTIPLIER = 2.0


def cost_per_token(model: str, *, ceiling_for_unknown: bool = False) -> tuple[float, float]:
    """Return ``(input, output)`` USD per token for ``model``."""
    for key, pricing in MODEL_PRICING.items():
        if model == key or model.startswith(key + "-"):
            return pricing
    return CEILING_PRICING if ceiling_for_unknown else FALLBACK_PRICING

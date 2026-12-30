"""Per-request/per-job LLM token cost estimation and concise telemetry log formatting."""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

# USD per 1M tokens: (input_per_1m, output_per_1m).
# Override or extend via LLM_PRICING_JSON env var without editing code.
DEFAULT_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "freemodel:*": (0.0, 0.0),
    "gemini:gemini-2.5-flash": (0.0, 0.0),
    "gemini:gemini-2.5-flash-lite": (0.0, 0.0),
    "gemini:*": (0.0, 0.0),
    "groq:*": (0.0, 0.0),
    "openrouter:*": (0.0, 0.0),
    "ollama:*": (0.0, 0.0),
    "mock:*": (0.0, 0.0),
    "avalai:gpt-6-luna": (0.075, 0.30),
    "avalai:gpt-5.4-mini": (0.15, 0.60),
    "avalai:*": (0.15, 0.60),
}


def parse_pricing_overrides(raw_json: str) -> dict[str, tuple[float, float]]:
    """Safely parses LLM_PRICING_JSON mapping 'provider:model' -> [in_per_1m, out_per_1m]."""
    raw = (raw_json or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Invalid LLM_PRICING_JSON; ignoring overrides")
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, tuple[float, float]] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not isinstance(v, (list, tuple)) or len(v) != 2:
            continue
        try:
            in_rate = max(0.0, float(v[0]))
            out_rate = max(0.0, float(v[1]))
        except (TypeError, ValueError):
            continue
        out[k.strip().lower()] = (in_rate, out_rate)
    return out


def estimate_cost_usd(
    provider: str,
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    overrides: dict[str, tuple[float, float]] | None = None,
) -> float:
    """Estimates USD cost from per-1M token rates (provider:model -> provider:* -> 0.0)."""
    p = (provider or "").strip().lower()
    m = (model_id or "").strip().lower()
    exact_key = f"{p}:{m}"
    wildcard_key = f"{p}:*"

    table = DEFAULT_PRICING_USD_PER_1M
    rates = None
    if overrides:
        rates = overrides.get(exact_key) or overrides.get(m) or overrides.get(wildcard_key)
    if rates is None:
        rates = table.get(exact_key) or table.get(m) or table.get(wildcard_key) or (0.0, 0.0)

    in_cost = max(0, int(input_tokens or 0)) * rates[0] / 1_000_000.0
    out_cost = max(0, int(output_tokens or 0)) * rates[1] / 1_000_000.0
    return in_cost + out_cost


def format_job_usage_log(
    job_id: int,
    provider: str,
    model_id: str,
    in_tok: int,
    out_tok: int,
    est_cost_usd: float,
) -> str:
    return (
        f"job={job_id} provider={provider} model={model_id} "
        f"in_tok={int(in_tok)} out_tok={int(out_tok)} est_cost_usd={est_cost_usd:.6f}"
    )

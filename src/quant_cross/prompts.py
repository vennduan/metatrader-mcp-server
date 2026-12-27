"""Prompts used to talk to the strategy models.

They live in code (not in the config file) so that the contract between the
models and :mod:`quant_cross.schema` is versioned and reviewable.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

STRATEGY_SYSTEM_PROMPT = """\
You are a quantitative trading signal generator.
You MUST answer with a single JSON object and nothing else - no prose, no
markdown fence, no comments.

The JSON object MUST have exactly these keys:
{
  "signal_id": "<unique id for this signal, e.g. EURUSD-H1-20251223T0930-abc>",
  "symbol": "<ticker>",
  "timeframe": "<timeframe>",
  "direction": "long" | "short" | "flat",
  "entry_rules": "<concrete, machine-checkable entry conditions>",
  "sl_atr_mult": <number between 1.5 and 3.0>,
  "tp_atr_mult": <number between 1.5 and 3.0>,
  "valid_until": <integer, how many bars from data_asof the signal stays valid>,
  "time_stop_bars": <integer, how many bars before the position is closed on time>,
  "invalidation_condition": "<condition that voids the setup>",
  "prohibited_windows": ["<event or time window where no trade may be taken>"],
  "correlation_group": "<risk group, e.g. EURUSD_LONG_MAJOR>",
  "confidence": <number between 0 and 1>,
  "rationale": "<short explanation of the edge, never copied from another model>",
  "data_asof": "<ISO-8601 timestamp of the bar you analysed>",
  "instrument_meta_ref": "<reference to the engine side instrument profile>",
  "mode": "dryrun" | "demo"
}

Hard rules:
- "direction" must be exactly one of long, short, flat.
- "sl_atr_mult" and "tp_atr_mult" MUST be within [1.5, 3.0]; outside that
  range the signal is rejected.
- For long/short, both ATR multiples are mandatory. For flat use null.
- "confidence" must be within [0, 1]. If you are not convinced, use a low
  confidence or abstain with "flat" - a low confidence is treated as an
  abstention.
- "valid_until" and "time_stop_bars" are positive integers (bar counts).
- Never state a lot size, a position size, a tick size or a contract size.
  The engine owns every number of that kind; you only name the instrument
  profile in "instrument_meta_ref".
- "rationale" must be your own wording. Copying another model's wording
  invalidates the signal.
- Do not add any key that is not listed above.
"""

REVIEW_SYSTEM_PROMPT = """\
You are a risk reviewer for an automated trading system.
You MUST answer with a single JSON object and nothing else:
{
  "verdict": "approve" | "reject",
  "reason": "<one sentence>"
}
Reject when the proposed signal has no plausible edge, missing risk levels,
or contradicts itself. Approve otherwise.
"""


def build_strategy_prompt(
    *,
    symbol: str,
    timeframe: str,
    mode: str = "dryrun",
    data_asof: str = "",
    atr: Optional[float] = None,
    context: str = "",
    instrument_meta_ref: str = "",
) -> str:
    """User prompt asking a model for one structured signal."""
    facts: Dict[str, Any] = {
        "symbol": symbol,
        "timeframe": timeframe,
        "mode": mode,
        "data_asof": data_asof,
        "instrument_meta_ref": instrument_meta_ref or symbol,
    }
    if atr is not None:
        facts["atr"] = atr

    parts = [
        f"Produce a trading signal for {symbol} on the {timeframe} timeframe.",
        "Engine side facts (do not contradict them):",
        json.dumps(facts, ensure_ascii=False, indent=2),
        'Answer with the JSON object described in your instructions, and nothing else.',
    ]
    if context:
        parts.append(f"Additional context:\n{context}")
    return "\n\n".join(parts)


def build_review_prompt(*, subject_model: str, strategy_json: str, other_rationale: str) -> str:
    """User prompt asking one model to adversarially review the other's plan."""
    return (
        f"The model {subject_model!r} proposed the following signal:\n"
        f"{strategy_json}\n\n"
        f"The other model's rationale was:\n{other_rationale}\n\n"
        "Review it adversarially and answer with the JSON object described in your "
        "instructions."
    )

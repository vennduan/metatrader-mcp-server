"""Strict schema for model generated trading signals.

The contract is intentionally narrow: a model must answer with a single JSON
object matching :class:`Strategy`. Anything else is a hard error
(:class:`~quant_cross.errors.StrategyParseError`).

Design rules coming from the trading desk:

* the model never states a position size, a lot size, a tick size or any
  other instrument number - it only references an engine side profile with
  ``instrument_meta_ref`` and expresses its stop/target as ATR multiples;
* ``sl_atr_mult`` / ``tp_atr_mult`` outside ``[1.5, 3.0]`` are rejected
  outright (never clamped);
* ``confidence`` may be missing - a missing confidence is an abstention, and
  an abstention is not an agreement.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from .errors import StrategyParseError

Direction = Literal["long", "short", "flat"]
RunMode = Literal["dryrun", "demo"]

DIRECTIONS = ("long", "short", "flat")
RUN_MODES = ("dryrun", "demo")

MIN_ATR_MULT = 1.5
MAX_ATR_MULT = 3.0

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


class Strategy(BaseModel):
    """A structured trading signal produced by one model."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    signal_id: str
    symbol: str
    timeframe: str
    direction: Direction
    entry_rules: str
    sl_atr_mult: Optional[float] = None
    tp_atr_mult: Optional[float] = None
    valid_until: int
    time_stop_bars: int
    invalidation_condition: str
    prohibited_windows: List[str] = []
    correlation_group: str
    confidence: Optional[float] = None
    rationale: str
    data_asof: str
    instrument_meta_ref: str
    mode: RunMode

    @field_validator("signal_id", "symbol", "timeframe", "correlation_group", "instrument_meta_ref")
    @classmethod
    def _not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("entry_rules", "invalidation_condition", "rationale")
    @classmethod
    def _not_empty_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("sl_atr_mult", "tp_atr_mult")
    @classmethod
    def _check_atr_mult(cls, value: Optional[float]) -> Optional[float]:
        if value is None:
            return None
        if value < MIN_ATR_MULT or value > MAX_ATR_MULT:
            # Out of range means "reject the signal", never "trim it".
            raise ValueError(
                f"ATR multiple must be within [{MIN_ATR_MULT}, {MAX_ATR_MULT}], got {value}"
            )
        return value

    @field_validator("confidence")
    @classmethod
    def _check_confidence(cls, value: Optional[float]) -> Optional[float]:
        if value is None:
            return None
        if value < 0 or value > 1:
            raise ValueError("confidence must be in [0, 1]")
        return value

    @field_validator("valid_until", "time_stop_bars")
    @classmethod
    def _check_positive_int(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be a positive number of bars")
        return value

    @field_validator("prohibited_windows")
    @classmethod
    def _check_windows(cls, value: List[str]) -> List[str]:
        return [str(item).strip() for item in value if str(item).strip()]

    @model_validator(mode="after")
    def _check_levels(self) -> "Strategy":
        if self.direction == "flat":
            return self
        if self.sl_atr_mult is None or self.tp_atr_mult is None:
            raise ValueError("sl_atr_mult and tp_atr_mult are required for long/short")
        return self

    @property
    def is_abstention(self) -> bool:
        """True when the model did not really commit to a direction."""
        return self.direction == "flat"

    def to_log_dict(self) -> Dict[str, Any]:
        """JSON friendly representation used in structured logs."""
        return self.model_dump(mode="json")


def extract_json_object(raw: str) -> str:
    """Return the JSON object contained in ``raw``.

    Handles plain JSON, JSON wrapped in a markdown fence, and JSON surrounded
    by chatter. Raises :class:`StrategyParseError` when no object is found.
    """
    if raw is None:
        raise StrategyParseError("model returned nothing", raw="")

    text = raw.strip()
    if not text:
        raise StrategyParseError("model returned an empty response", raw=raw)

    fenced = _FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()

    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise StrategyParseError("no JSON object found in model response", raw=raw)
        text = text[start : end + 1]

    return text


def parse_strategy(raw: str, *, model: str = "") -> Strategy:
    """Parse a raw model response into a :class:`Strategy`.

    Raises:
        StrategyParseError: the response is not valid JSON, is not an object,
            or does not satisfy the schema.
    """
    try:
        payload = json.loads(extract_json_object(raw))
    except StrategyParseError:
        raise
    except json.JSONDecodeError as exc:
        raise StrategyParseError(f"invalid JSON: {exc}", model=model, raw=raw) from exc

    if not isinstance(payload, dict):
        raise StrategyParseError("strategy JSON must be an object", model=model, raw=raw)

    return parse_strategy_object(payload, model=model, raw=raw)


def parse_strategy_object(payload: Dict[str, Any], *, model: str = "", raw: str = "") -> Strategy:
    """Validate an already decoded mapping against the strategy schema."""
    try:
        return Strategy.model_validate(payload)
    except Exception as exc:  # pydantic ValidationError and friends
        raise StrategyParseError(f"schema validation failed: {exc}", model=model, raw=raw) from exc

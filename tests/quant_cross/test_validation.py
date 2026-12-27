"""Cross validation tests - the five conditions plus the anti-copy check."""

from __future__ import annotations

import json

import pytest

from conftest import make_strategy, signal_payload
from quant_cross.config import CrossConfig
from quant_cross.errors import StrategyParseError
from quant_cross.llm.mock import MockLLMClient
from quant_cross.strategies import generate_strategies
from quant_cross.validation import cross_validate, similarity

CROSS = CrossConfig()
ENTRY = 1.1
ATR = 0.002


def _validate(first, second, **kwargs):
    options = {
        "entry_price": ENTRY,
        "atr": ATR,
        "min_confidence": 0.6,
        "cross": CROSS,
        "bar_minutes": 60,
    }
    options.update(kwargs)
    return cross_validate(first, second, **options)


def _second(**overrides):
    """Second model signal with its own wording (the anti-copy check)."""
    payload = {
        "signal_id": "b",
        "rationale": "an independent wording of the very same trade idea",
    }
    payload.update(overrides)
    return make_strategy(**payload)


# ------------------------------------------------------- (a) same, confident
def test_same_direction_high_confidence_agrees():
    first = make_strategy(signal_id="a", sl_atr_mult=2.0, tp_atr_mult=2.5)
    second = _second(
        sl_atr_mult=2.2,
        tp_atr_mult=2.6,
        rationale="a completely different explanation of the same setup",
    )
    verdict = _validate(first, second)
    assert verdict.agreed is True
    assert verdict.direction == "long"
    assert verdict.reasons == []


def test_same_direction_low_confidence_abstains():
    first = make_strategy(signal_id="a", confidence=0.7)
    second = _second(confidence=0.5)
    verdict = _validate(first, second)
    assert verdict.agreed is False
    assert any("second_abstained" in reason for reason in verdict.reasons)


def test_missing_confidence_abstains():
    first = make_strategy(signal_id="a")
    second = _second(confidence=None)
    verdict = _validate(first, second)
    assert verdict.agreed is False
    assert any("missing_confidence" in reason for reason in verdict.reasons)


def test_opposite_direction_is_rejected():
    first = make_strategy(signal_id="a", direction="long")
    second = _second(direction="short")
    verdict = _validate(first, second)
    assert verdict.agreed is False
    assert any("direction_mismatch" in reason for reason in verdict.reasons)


def test_both_flat_is_rejected():
    first = make_strategy(signal_id="a", direction="flat", sl_atr_mult=None, tp_atr_mult=None)
    second = _second(direction="flat", sl_atr_mult=None, tp_atr_mult=None)
    verdict = _validate(first, second)
    assert verdict.agreed is False


# ---------------------------------------------------------- (b) stop / target
def test_sl_deviation_over_threshold_is_rejected():
    first = make_strategy(signal_id="a", sl_atr_mult=1.5)
    second = _second(sl_atr_mult=3.0)
    verdict = _validate(first, second)
    assert verdict.agreed is False
    assert any("sl_deviation_too_large" in reason for reason in verdict.reasons)


def test_sl_deviation_within_threshold_passes():
    first = make_strategy(signal_id="a", sl_atr_mult=2.0)
    second = _second(sl_atr_mult=2.1)
    verdict = _validate(first, second)
    assert verdict.agreed is True


def test_missing_stop_is_rejected():
    first = make_strategy(signal_id="a")
    second = _second()
    # a flat signal carries no stop and must not reach the risk engine
    flat = make_strategy(signal_id="c", direction="flat", sl_atr_mult=None, tp_atr_mult=None)
    verdict = _validate(flat, second)
    assert verdict.agreed is False


# --------------------------------------------------------- (c) valid_until
def test_non_overlapping_windows_are_rejected():
    first = make_strategy(signal_id="a", valid_until=1, data_asof="2026-12-23T09:00:00Z")
    second = _second(valid_until=1, data_asof="2026-12-23T20:00:00Z")
    verdict = _validate(first, second, now=None)
    assert verdict.agreed is False
    assert any("valid_until_no_overlap" in reason for reason in verdict.reasons)


def test_overlapping_windows_pass():
    first = make_strategy(signal_id="a", valid_until=12, data_asof="2026-12-23T09:00:00Z")
    second = _second(valid_until=12, data_asof="2026-12-23T09:30:00Z")
    verdict = _validate(first, second, now=None)
    assert verdict.agreed is True


def test_expired_window_is_rejected():
    from datetime import datetime, timezone

    first = make_strategy(signal_id="a", valid_until=1, data_asof="2026-12-23T00:00:00Z")
    second = _second(valid_until=1, data_asof="2026-12-23T00:30:00Z")
    verdict = _validate(first, second, now=datetime(2026, 12, 23, 12, tzinfo=timezone.utc))
    assert verdict.agreed is False
    assert any("expired" in reason for reason in verdict.reasons)


# ------------------------------------------------- (d) sizing from the wider stop
def test_position_is_sized_from_the_wider_stop():
    first = make_strategy(signal_id="a", sl_atr_mult=2.0, tp_atr_mult=2.5)
    second = _second(
        sl_atr_mult=2.4,
        tp_atr_mult=2.8,
        rationale="another distinct description of the same market behaviour",
    )
    verdict = _validate(first, second)
    assert verdict.agreed is True
    assert verdict.sl_mult == 2.4  # the wider stop wins
    assert verdict.tp_mult == 2.5  # the closer target wins
    assert verdict.sl_distance == pytest.approx(2.4 * ATR)
    assert verdict.sl_price == pytest.approx(ENTRY - 2.4 * ATR)
    assert verdict.tp_price == pytest.approx(ENTRY + 2.5 * ATR)


# ------------------------------------------------------------- anti-copy
def test_identical_rationales_are_an_invalid_consensus():
    rationale = "the trend is up and volatility is compressed near support"
    first = make_strategy(signal_id="a", rationale=rationale)
    second = _second(rationale=rationale)
    verdict = _validate(first, second)
    assert verdict.agreed is False
    assert any("invalid_consensus" in reason for reason in verdict.reasons)


def test_similarity_helper():
    assert similarity("hello world", "hello world") == pytest.approx(1.0)
    assert similarity("hello world", "totally different text") < 0.5


# ------------------------------------------------------- parse failure path
def test_parse_failure_raises_instead_of_being_swallowed():
    clients = {
        "gpt": MockLLMClient(name="gpt", responses=[json.dumps(signal_payload())]),
        "deepseek": MockLLMClient(name="deepseek", responses=["this is not json"]),
    }
    with pytest.raises(StrategyParseError) as excinfo:
        generate_strategies(clients, symbol="EURUSD", timeframe="H1")
    assert "deepseek" in str(excinfo.value)
    assert excinfo.value.raw == "this is not json"


def test_generate_strategies_parses_both_models():
    clients = {
        "gpt": MockLLMClient(name="gpt", responses=[json.dumps(signal_payload(signal_id="a"))]),
        "deepseek": MockLLMClient(
            name="deepseek", responses=[json.dumps(signal_payload(signal_id="b"))]
        ),
    }
    bundle = generate_strategies(clients, symbol="EURUSD", timeframe="H1")
    assert bundle.ok is True
    assert bundle.get("gpt").strategy.signal_id == "a"
    assert bundle.get("deepseek").strategy.signal_id == "b"

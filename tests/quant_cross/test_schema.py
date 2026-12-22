"""Schema tests: the model output contract."""

from __future__ import annotations

import json

import pytest

from conftest import signal_payload
from quant_cross.errors import StrategyParseError
from quant_cross.schema import (
    MAX_ATR_MULT,
    MIN_ATR_MULT,
    Strategy,
    extract_json_object,
    parse_strategy,
)


def test_parse_valid_strategy():
    strategy = parse_strategy(json.dumps(signal_payload()), model="gpt")
    assert strategy.symbol == "EURUSD"
    assert strategy.direction == "long"
    assert strategy.sl_atr_mult == 2.0


def test_parse_accepts_markdown_fence():
    raw = "```json\n" + json.dumps(signal_payload()) + "\n```"
    strategy = parse_strategy(raw)
    assert strategy.signal_id == "sig-a"


def test_parse_rejects_invalid_json():
    with pytest.raises(StrategyParseError):
        parse_strategy("not json at all", model="gpt")


def test_parse_rejects_non_object_json():
    with pytest.raises(StrategyParseError):
        parse_strategy("[1, 2, 3]", model="gpt")


def test_extra_fields_are_forbidden():
    # the model must not be able to smuggle in a position size
    payload = signal_payload(size_pct=50)
    with pytest.raises(StrategyParseError):
        parse_strategy(json.dumps(payload))


def test_lot_size_field_is_rejected():
    payload = signal_payload(lots=3)
    with pytest.raises(StrategyParseError):
        parse_strategy(json.dumps(payload))


@pytest.mark.parametrize("mult", [0.5, 1.49, 3.01, 10.0])
def test_atr_multiples_out_of_range_are_rejected(mult):
    payload = signal_payload(sl_atr_mult=mult)
    with pytest.raises(StrategyParseError):
        parse_strategy(json.dumps(payload))


def test_atr_multiple_boundary_values_are_accepted():
    payload = signal_payload(sl_atr_mult=MIN_ATR_MULT, tp_atr_mult=MAX_ATR_MULT)
    strategy = parse_strategy(json.dumps(payload))
    assert strategy.sl_atr_mult == MIN_ATR_MULT
    assert strategy.tp_atr_mult == MAX_ATR_MULT


def test_missing_required_field_is_rejected():
    payload = signal_payload()
    del payload["valid_until"]
    with pytest.raises(StrategyParseError):
        parse_strategy(json.dumps(payload))


def test_confidence_out_of_range_is_rejected():
    with pytest.raises(StrategyParseError):
        parse_strategy(json.dumps(signal_payload(confidence=1.4)))


def test_missing_confidence_is_allowed_but_is_an_abstention():
    payload = signal_payload()
    del payload["confidence"]
    strategy = parse_strategy(json.dumps(payload))
    assert strategy.confidence is None


def test_flat_signal_does_not_need_atr_multiples():
    payload = signal_payload(direction="flat", sl_atr_mult=None, tp_atr_mult=None)
    strategy = parse_strategy(json.dumps(payload))
    assert strategy.direction == "flat"


def test_long_signal_requires_atr_multiples():
    payload = signal_payload(sl_atr_mult=None)
    with pytest.raises(StrategyParseError):
        parse_strategy(json.dumps(payload))


def test_invalid_direction_is_rejected():
    with pytest.raises(StrategyParseError):
        parse_strategy(json.dumps(signal_payload(direction="buy")))


def test_invalid_mode_is_rejected():
    with pytest.raises(StrategyParseError):
        parse_strategy(json.dumps(signal_payload(mode="live")))


def test_extract_json_object_reports_error():
    with pytest.raises(StrategyParseError):
        extract_json_object("no braces here")


def test_strategy_log_dict_is_json_serialisable():
    strategy = Strategy.model_validate(signal_payload())
    assert json.loads(json.dumps(strategy.to_log_dict()))["symbol"] == "EURUSD"

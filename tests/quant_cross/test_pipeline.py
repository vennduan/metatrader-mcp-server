"""End to end pipeline tests (offline, mock models, dry run adapter)."""

from __future__ import annotations

import json

import pytest

from conftest import signal_payload
from quant_cross.config import config_from_dict
from quant_cross.execution.dryrun import DryRunExecutionAdapter
from quant_cross.llm.mock import MockLLMClient
from quant_cross.pipeline import QuantCrossPipeline
from quant_cross.portfolio import PortfolioState

RATIONALE_B = "an independent wording of the very same trade idea"


def _clients(first=None, second=None):
    return {
        "gpt": MockLLMClient(name="gpt", responses=[first or json.dumps(signal_payload(signal_id="a"))]),
        "deepseek": MockLLMClient(
            name="deepseek",
            responses=[
                second
                or json.dumps(
                    signal_payload(
                        signal_id="b",
                        rationale=RATIONALE_B,
                        sl_atr_mult=2.2,
                        tp_atr_mult=2.6,
                    )
                )
            ],
        ),
    }


def _pipeline(config, clients=None, adapter=None):
    adapter = adapter or DryRunExecutionAdapter()
    return QuantCrossPipeline(
        config=config,
        clients=clients or _clients(),
        adapter=adapter,
        portfolio=PortfolioState(),
    ), adapter


def test_agreeing_models_execute_a_dry_run_trade(config):
    pipeline, adapter = _pipeline(config)
    result = pipeline.run_round()

    assert result.outcome == "executed"
    assert result.record["risk"]["allowed"] is True
    assert result.record["execution"]["ok"] is True
    assert len(adapter.intents) == 1

    intent = adapter.intents[0]
    assert intent.symbol == "EURUSD"
    assert intent.direction == "long"
    # 25 USD risk over a 0.0044 stop -> 0.05 lots
    assert intent.volume == pytest.approx(0.05)
    assert intent.stop_loss == pytest.approx(1.1 - 2.2 * 0.002)
    assert intent.risk_amount == pytest.approx(25.0)


def test_disagreeing_models_do_not_trade(config):
    short = json.dumps(signal_payload(signal_id="b", direction="short", rationale=RATIONALE_B))
    pipeline, adapter = _pipeline(config, clients=_clients(second=short))
    result = pipeline.run_round()

    assert result.outcome == "skipped"
    assert "direction_mismatch" in result.record["reason"]
    assert adapter.intents == []


def test_low_confidence_models_do_not_trade(config):
    low = json.dumps(
        signal_payload(signal_id="b", confidence=0.4, rationale=RATIONALE_B)
    )
    pipeline, adapter = _pipeline(config, clients=_clients(second=low))
    result = pipeline.run_round()

    assert result.outcome == "skipped"
    assert "abstained" in result.record["reason"]
    assert adapter.intents == []


def test_parse_failure_is_reported_and_nothing_is_traded(config):
    pipeline, adapter = _pipeline(config, clients=_clients(second="garbage"))
    result = pipeline.run_round()

    assert result.outcome == "failed"
    assert "strategy_parse_error" in result.record["reason"]
    assert adapter.intents == []


def test_risk_block_stops_the_trade(config_dict):
    config_dict["account"]["open_positions"] = 3
    config = config_from_dict(config_dict)
    pipeline, adapter = _pipeline(config)
    result = pipeline.run_round()

    assert result.outcome == "skipped"
    assert "risk_rejected" in result.record["reason"]
    assert adapter.intents == []


def test_duplicate_signal_is_not_executed_twice(config):
    pipeline, adapter = _pipeline(config)
    first = pipeline.run_round()
    assert first.outcome == "executed"

    second = pipeline.run_round()
    assert second.outcome == "skipped"
    assert "duplicate_signal" in second.record["reason"]
    assert len(adapter.intents) == 1


def test_correlation_group_limit_blocks_a_second_trade(config_dict):
    config_dict["risk"] = {"max_positions_per_correlation_group": 1}
    config = config_from_dict(config_dict)
    # a second, different signal so the idempotency check does not fire first
    clients = {
        "gpt": MockLLMClient(
            name="gpt",
            responses=[
                json.dumps(signal_payload(signal_id="a")),
                json.dumps(signal_payload(signal_id="a2")),
            ],
        ),
        "deepseek": MockLLMClient(
            name="deepseek",
            responses=[
                json.dumps(
                    signal_payload(
                        signal_id="b", rationale=RATIONALE_B, sl_atr_mult=2.2, tp_atr_mult=2.6
                    )
                ),
                json.dumps(
                    signal_payload(
                        signal_id="b2", rationale=RATIONALE_B, sl_atr_mult=2.2, tp_atr_mult=2.6
                    )
                ),
            ],
        ),
    }
    pipeline, adapter = _pipeline(config, clients=clients)
    assert pipeline.run_round().outcome == "executed"

    second = pipeline.run_round()
    assert second.outcome == "skipped"
    assert "risk_rejected" in second.record["reason"]
    assert len(adapter.intents) == 1


def test_unknown_instrument_reference_is_rejected(config):
    bad = json.dumps(signal_payload(signal_id="b", instrument_meta_ref="UNKNOWN"))
    pipeline, adapter = _pipeline(config, clients=_clients(second=bad))
    result = pipeline.run_round()

    assert result.outcome == "rejected"
    assert "unknown_instrument_meta_ref" in result.record["reason"]
    assert adapter.intents == []


def test_model_may_not_request_demo_mode_while_engine_is_dry_run(config):
    demo = json.dumps(signal_payload(signal_id="b", mode="demo", rationale=RATIONALE_B))
    pipeline, adapter = _pipeline(config, clients=_clients(second=demo))
    result = pipeline.run_round()

    assert result.outcome == "rejected"
    assert "mode_mismatch" in result.record["reason"]
    assert adapter.intents == []


def test_identical_rationales_are_rejected_as_invalid_consensus(config):
    same = json.dumps(signal_payload(signal_id="b", rationale=signal_payload()["rationale"]))
    pipeline, adapter = _pipeline(config, clients=_clients(second=same))
    result = pipeline.run_round()

    assert result.outcome == "skipped"
    assert "invalid_consensus" in result.record["reason"]
    assert adapter.intents == []

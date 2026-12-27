"""Breaker tests - the monthly drawdown stop and the manual reset."""

from __future__ import annotations

import json

import pytest

from conftest import signal_payload
from quant_cross.breaker import Breaker
from quant_cross.config import config_from_dict
from quant_cross.errors import ExecutionGuardError
from quant_cross.execution.dryrun import DryRunExecutionAdapter
from quant_cross.llm.mock import MockLLMClient
from quant_cross.pipeline import QuantCrossPipeline
from quant_cross.portfolio import PortfolioState

RATIONALE_B = "an independent wording of the very same trade idea"


def _clients():
    return {
        "gpt": MockLLMClient(name="gpt", responses=[json.dumps(signal_payload(signal_id="a"))]),
        "deepseek": MockLLMClient(
            name="deepseek",
            responses=[
                json.dumps(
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


def test_breaker_trips_on_the_monthly_drawdown_limit(tmp_path, config_dict):
    config_dict["account"]["monthly_drawdown_pct"] = 4.0
    config_dict["breaker"]["state_file"] = str(tmp_path / "breaker_state.json")
    config = config_from_dict(config_dict)

    adapter = DryRunExecutionAdapter()
    pipeline = QuantCrossPipeline(
        config=config,
        clients=_clients(),
        adapter=adapter,
        portfolio=PortfolioState(),
    )
    result = pipeline.run_round()

    assert result.outcome == "skipped"
    assert "breaker_tripped" in result.record["reason"]
    assert adapter.intents == []

    state_file = tmp_path / "breaker_state.json"
    assert state_file.exists()
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["tripped"] is True


def test_a_tripped_breaker_blocks_a_restart(tmp_path, config_dict):
    config_dict["breaker"]["state_file"] = str(tmp_path / "breaker_state.json")
    config = config_from_dict(config_dict)
    breaker = Breaker(config.breaker)

    breaker.trip("test")
    assert breaker.is_tripped() is True
    with pytest.raises(ExecutionGuardError) as excinfo:
        breaker.require_clear(context="demo trading")
    assert "human must review" in str(excinfo.value)

    # a human clears it
    breaker.reset()
    assert breaker.is_tripped() is False
    breaker.require_clear(context="demo trading")


def test_breaker_state_file_is_not_written_when_nothing_trips(tmp_path, config_dict):
    config_dict["breaker"]["state_file"] = str(tmp_path / "breaker_state.json")
    config = config_from_dict(config_dict)
    breaker = Breaker(config.breaker)
    assert breaker.load().tripped is False
    assert not (tmp_path / "breaker_state.json").exists()

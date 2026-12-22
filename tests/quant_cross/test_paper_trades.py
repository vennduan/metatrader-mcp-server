"""Paper trade closure and the statistics it feeds."""

from __future__ import annotations

import json

import pytest

from conftest import signal_payload
from quant_cross.config import config_from_dict
from quant_cross.execution.dryrun import DryRunExecutionAdapter
from quant_cross.llm.mock import MockLLMClient
from quant_cross.pipeline import QuantCrossPipeline
from quant_cross.portfolio import PortfolioState
from quant_cross.pricing import ReplayPriceProvider
from quant_cross.stats import collect_stats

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


def test_a_paper_trade_is_closed_when_the_target_is_hit(tmp_path, config_dict):
    config_dict["pricing"] = {"price_series": {"EURUSD": [1.1, 1.106]}}
    config_dict["general"]["log_dir"] = str(tmp_path)
    config = config_from_dict(config_dict)

    records = []
    adapter = DryRunExecutionAdapter()
    pipeline = QuantCrossPipeline(
        config=config,
        clients=_clients(),
        adapter=adapter,
        price_provider=ReplayPriceProvider(config),
        portfolio=PortfolioState(),
        logger=records.append,
    )

    first = pipeline.run_round()
    assert first.outcome == "executed"

    pipeline.price_provider.advance()
    pipeline.run_round()

    closures = [record for record in records if record.get("kind") == "closure"]
    assert len(closures) == 1
    assert closures[0]["status"] == "win"
    assert closures[0]["models"] == ["gpt", "deepseek"]
    assert closures[0]["r_multiple"] > 0


def test_a_paper_trade_that_hits_the_stop_counts_as_a_loss(tmp_path, config_dict):
    config_dict["pricing"] = {"price_series": {"EURUSD": [1.1, 1.09]}}
    config = config_from_dict(config_dict)

    records = []
    adapter = DryRunExecutionAdapter()
    pipeline = QuantCrossPipeline(
        config=config,
        clients=_clients(),
        adapter=adapter,
        price_provider=ReplayPriceProvider(config),
        portfolio=PortfolioState(),
        logger=records.append,
    )

    pipeline.run_round()
    pipeline.price_provider.advance()
    pipeline.run_round()

    closures = [record for record in records if record.get("kind") == "closure"]
    assert len(closures) == 1
    assert closures[0]["status"] == "loss"
    assert closures[0]["r_multiple"] == -1.0


def test_the_closure_feeds_the_win_rate(tmp_path, config_dict):
    config_dict["pricing"] = {"price_series": {"EURUSD": [1.1, 1.106]}}
    config = config_from_dict(config_dict)

    stats_dir = tmp_path / "quant_cross"
    stats_dir.mkdir(parents=True)
    log_file = stats_dir / "run.jsonl"

    records = []
    adapter = DryRunExecutionAdapter(log_path=log_file)
    pipeline = QuantCrossPipeline(
        config=config,
        clients=_clients(),
        adapter=adapter,
        price_provider=ReplayPriceProvider(config),
        portfolio=PortfolioState(),
        logger=records.append,
    )

    pipeline.run_round()
    pipeline.price_provider.advance()
    pipeline.run_round()

    with log_file.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    report = collect_stats(stats_dir)
    gpt = report.models["gpt"]
    assert gpt.signals == 1
    assert gpt.wins == 1
    assert gpt.win_rate == 1.0
    assert gpt.expectancy == pytest.approx(1.1363, abs=1e-3)

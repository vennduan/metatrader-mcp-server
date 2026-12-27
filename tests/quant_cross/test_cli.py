"""CLI and statistics tests."""

from __future__ import annotations

import json

import pytest

from quant_cross.cli import main
from quant_cross.config import config_from_dict
from quant_cross.stats import collect_stats, evaluate_demo_gate, format_stats_report


def _write_config(tmp_path, config_dict, name="config.toml"):
    """Write the config dict as TOML (tomllib only reads, so we render it)."""
    path = tmp_path / name
    path.write_text(_render(config_dict), encoding="utf-8")
    return path


def _render(data, prefix=""):
    lines = []
    scalars = {}
    tables = {}
    for key, value in data.items():
        if isinstance(value, dict):
            tables[key] = value
        else:
            scalars[key] = value
    for key, value in scalars.items():
        lines.append(f"{key} = {_toml_value(value)}")
    for key, value in tables.items():
        lines.append("")
        lines.append(f"[{prefix}{key}]")
        lines.append(_render(value, prefix=f"{prefix}{key}.").strip("\n"))
    return "\n".join(lines) + "\n"


def _toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    return json.dumps(str(value))


def test_cli_run_once_prints_one_json_record(tmp_path, capsys, config_dict):
    import json as json_module

    config_dict["general"]["log_dir"] = str(tmp_path / "logs")
    config_dict["llm"]["gpt"]["mock_response"] = json_module.dumps(
        {
            "signal_id": "a",
            "symbol": "EURUSD",
            "timeframe": "H1",
            "direction": "long",
            "entry_rules": "close above the 20 EMA",
            "sl_atr_mult": 2.0,
            "tp_atr_mult": 2.5,
            "valid_until": 12,
            "time_stop_bars": 8,
            "invalidation_condition": "close below the 50 EMA",
            "prohibited_windows": [],
            "correlation_group": "EURUSD_MAJOR",
            "confidence": 0.7,
            "rationale": "trend continuation above the 20 EMA",
            "data_asof": "2026-12-23T09:00:00Z",
            "instrument_meta_ref": "EURUSD",
            "mode": "dryrun",
        }
    )
    config_dict["llm"]["deepseek"]["mock_response"] = json_module.dumps(
        {
            "signal_id": "b",
            "symbol": "EURUSD",
            "timeframe": "H1",
            "direction": "long",
            "entry_rules": "break of the previous swing high",
            "sl_atr_mult": 2.2,
            "tp_atr_mult": 2.6,
            "valid_until": 12,
            "time_stop_bars": 8,
            "invalidation_condition": "break of the session low",
            "prohibited_windows": [],
            "correlation_group": "EURUSD_MAJOR",
            "confidence": 0.68,
            "rationale": "range breakout with expanding volatility",
            "data_asof": "2026-12-23T09:00:00Z",
            "instrument_meta_ref": "EURUSD",
            "mode": "dryrun",
        }
    )

    config_path = _write_config(tmp_path, config_dict)
    exit_code = main(["run", "--config", str(config_path), "--once"])

    assert exit_code == 0
    out = capsys.readouterr().out.strip().splitlines()
    record = json.loads(out[0])
    assert record["outcome"] == "executed"
    assert record["execution"]["mode"] == "dryrun"
    assert record["intent"]["volume"] == pytest.approx(0.05)


def test_stats_command_prints_a_table(tmp_path, capsys, config_dict):
    config_dict["demo_gate"]["stats_dir"] = str(tmp_path / "logs" / "quant_cross")
    config_path = _write_config(tmp_path, config_dict)

    exit_code = main(["--config", str(config_path), "--stats"])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "model" in out
    assert "demo gate" in out


def test_demo_mode_is_refused_without_dry_run_history(tmp_path, capsys, config_dict):
    config_dict["execution"]["mode"] = "demo"
    config_dict["demo_gate"]["stats_dir"] = str(tmp_path / "logs" / "quant_cross")
    config_dict["breaker"]["state_file"] = str(tmp_path / "breaker_state.json")
    config_path = _write_config(tmp_path, config_dict)

    exit_code = main(["run", "--config", str(config_path), "--once"])
    assert exit_code == 2
    assert "demo gate not satisfied" in capsys.readouterr().err


def test_demo_gate_blocks_without_dry_run_history(tmp_path, config_dict):
    from quant_cross.config import DemoGateConfig

    config = config_from_dict(config_dict)
    report = collect_stats(tmp_path / "empty")
    ok, messages = evaluate_demo_gate(report, config.demo_gate)
    assert ok is False
    assert any("dry-run signals" in message for message in messages)


def test_stats_aggregates_wins_and_expectancy(tmp_path):
    stats_dir = tmp_path / "quant_cross"
    stats_dir.mkdir(parents=True)
    records = [
        {
            "ts": "2026-12-01T00:00:00Z",
            "outcome": "executed",
            "strategies": {"gpt": {"ok": True}, "deepseek": {"ok": True}},
            "result": {"status": "win", "r_multiple": 1.5},
        },
        {
            "ts": "2026-12-29T00:00:00Z",
            "outcome": "executed",
            "strategies": {"gpt": {"ok": True}, "deepseek": {"ok": True}},
            "result": {"status": "loss", "r_multiple": -1.0},
        },
    ]
    with (stats_dir / "2026.jsonl").open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")

    report = collect_stats(stats_dir)
    gpt = report.models["gpt"]
    assert gpt.signals == 2
    assert gpt.wins == 1
    assert gpt.losses == 1
    assert gpt.win_rate == 0.5
    assert gpt.expectancy == 0.25
    assert report.coverage_weeks == pytest.approx(4.0, abs=0.01)
    assert gpt.weeks, "weekly buckets are expected"
    assert sum(bucket["signals"] for bucket in gpt.weeks.values()) == 2
    assert "model" in format_stats_report(report)

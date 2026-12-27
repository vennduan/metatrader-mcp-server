"""The demo gate and its explicit, auditable override."""

from __future__ import annotations

import json

import pytest

from conftest import signal_payload
from quant_cross.cli import _check_demo_guards, main
from quant_cross.config import config_from_dict
from quant_cross.errors import ExecutionGuardError


def _with_valid_mocks(config_dict):
    """Give the mock models a valid signal so the round can succeed."""
    config_dict["llm"]["gpt"]["mock_response"] = json.dumps(signal_payload(signal_id="a"))
    config_dict["llm"]["deepseek"]["mock_response"] = json.dumps(
        signal_payload(
            signal_id="b",
            rationale="an independent wording of the very same trade idea",
            sl_atr_mult=2.2,
            tp_atr_mult=2.6,
        )
    )
    return config_dict


def _demo_config(config_dict, **execution_overrides):
    config_dict["execution"] = {"mode": "demo", **execution_overrides}
    config_dict["demo_gate"]["stats_dir"] = "logs/quant_cross"
    return config_from_dict(config_dict)


def test_the_gate_blocks_an_unseasoned_demo(config_dict):
    config = _demo_config(config_dict)
    with pytest.raises(ExecutionGuardError) as excinfo:
        _check_demo_guards(config)
    assert "demo gate not satisfied" in str(excinfo.value)


def test_the_override_is_accepted_and_recorded(config_dict):
    config = _demo_config(config_dict)
    info = _check_demo_guards(config, allow_unseasoned=True)

    assert info.demo_gate_overridden is True
    assert info.gate_passed is False
    assert info.signals >= 0
    assert info.coverage_weeks >= 0.0

    record = info.to_log_dict()
    assert record["kind"] == "guard"
    assert record["demo_gate_overridden"] is True
    assert record["signals"] == info.signals
    assert "coverage_weeks" in record


def test_the_config_can_allow_the_override(config_dict):
    config_dict["demo_gate"]["allow_unseasoned"] = True
    config = _demo_config(config_dict)
    info = _check_demo_guards(config)
    assert info.demo_gate_overridden is True


def test_the_override_never_grants_live_trading(config_dict):
    # live without the acknowledgement is refused, override or not
    config = _demo_config(config_dict, live=True, i_understand_live_risk=False)
    with pytest.raises(ExecutionGuardError) as excinfo:
        _check_demo_guards(config, allow_unseasoned=True)
    assert "i_understand_live_risk" in str(excinfo.value)


def test_live_trading_cannot_use_the_override(config_dict, tmp_path):
    # live with the acknowledgement and the written authorization still needs
    # a seasoned dry-run history
    authorization = tmp_path / "live_authorization.txt"
    authorization.write_text("AUTHORIZED_FOR_LIVE_TRADING - owner", encoding="utf-8")
    config = _demo_config(
        config_dict,
        live=True,
        i_understand_live_risk=True,
        live_authorization_file=str(authorization),
    )
    with pytest.raises(ExecutionGuardError) as excinfo:
        _check_demo_guards(config, allow_unseasoned=True)
    assert "live trading cannot be overridden" in str(excinfo.value)


def test_live_plus_acknowledgement_without_written_authorization_is_refused(config_dict):
    # second gate alone is not enough: the written authorization is required
    config = _demo_config(config_dict, live=True, i_understand_live_risk=True)
    with pytest.raises(ExecutionGuardError) as excinfo:
        _check_demo_guards(config, allow_unseasoned=True)
    assert "written owner authorization" in str(excinfo.value)


def test_live_with_an_authorization_file_missing_the_marker_is_refused(config_dict, tmp_path):
    authorization = tmp_path / "live_authorization.txt"
    authorization.write_text("please let me trade live", encoding="utf-8")
    config = _demo_config(
        config_dict,
        live=True,
        i_understand_live_risk=True,
        live_authorization_file=str(authorization),
    )
    with pytest.raises(ExecutionGuardError) as excinfo:
        _check_demo_guards(config)
    assert "AUTHORIZED_FOR_LIVE_TRADING" in str(excinfo.value)


def test_the_guard_record_is_the_first_line_of_the_log(tmp_path, capsys, config_dict):
    config_dict["general"]["log_dir"] = str(tmp_path / "logs")
    config_path = tmp_path / "config.toml"
    config_path.write_text(_render(_with_valid_mocks(config_dict)), encoding="utf-8")

    exit_code = main(["run", "--config", str(config_path), "--once"])
    assert exit_code == 0

    log_files = sorted((tmp_path / "logs" / "quant_cross").glob("*.jsonl"))
    assert log_files
    first_line = log_files[0].read_text(encoding="utf-8").splitlines()[0]
    record = json.loads(first_line)
    assert record["kind"] == "guard"
    assert record["demo_gate_overridden"] is False
    assert "signals" in record and "coverage_weeks" in record


def test_the_flag_is_ignored_in_dryrun_mode(tmp_path, capsys, config_dict):
    config_dict["general"]["log_dir"] = str(tmp_path / "logs")
    config_path = tmp_path / "config.toml"
    config_path.write_text(_render(_with_valid_mocks(config_dict)), encoding="utf-8")

    exit_code = main(
        ["run", "--config", str(config_path), "--once", "--allow-unseasoned-demo"]
    )
    assert exit_code == 0
    assert "ignored in dryrun mode" in capsys.readouterr().err


def test_the_guard_record_is_written_even_when_the_demo_start_fails(tmp_path, config_dict):
    # no MT5 on this machine: the start fails, but the audit trail is on disk
    config_dict["general"]["log_dir"] = str(tmp_path / "logs")
    config_dict["demo_gate"]["stats_dir"] = str(tmp_path / "logs" / "quant_cross")
    config_dict["execution"] = {"mode": "demo"}
    config_path = tmp_path / "config.toml"
    config_path.write_text(_render(_with_valid_mocks(config_dict)), encoding="utf-8")

    exit_code = main(
        ["run", "--config", str(config_path), "--once", "--allow-unseasoned-demo"]
    )
    assert exit_code == 1  # the MT5 terminal is not available here

    log_files = sorted((tmp_path / "logs" / "quant_cross").glob("*.jsonl"))
    assert log_files
    first_line = json.loads(log_files[0].read_text(encoding="utf-8").splitlines()[0])
    assert first_line["kind"] == "guard"
    assert first_line["demo_gate_overridden"] is True
    assert first_line["mode"] == "demo"
    assert "coverage_weeks" in first_line


def _render(data, prefix=""):
    """Render a dict as TOML tables (scalars first, then sub tables)."""
    lines = []
    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    tables = {k: v for k, v in data.items() if isinstance(v, dict)}
    for key, value in scalars.items():
        lines.append(f"{key} = {_toml_value(value)}")
    for key, value in tables.items():
        lines.append("")
        lines.append(f"[{prefix}{key}]")
        body = _render(value, prefix=f"{prefix}{key}.")
        if body.strip():
            lines.append(body)
    return "\n".join(lines)


def _toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    return json.dumps(str(value))

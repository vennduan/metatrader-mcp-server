"""Execution adapter tests: dry run end to end and the MT5 guards (mocked)."""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from quant_cross.config import config_from_dict
from quant_cross.errors import ExecutionGuardError
from quant_cross.execution.dryrun import DryRunExecutionAdapter
from quant_cross.execution.mt5 import MT5ExecutionAdapter
from quant_cross.sizing import compute_volume

NEWLINE_MARKER = chr(10) + "owner: Venn"


def _intent(**overrides):
    from quant_cross.execution.base import OrderIntent

    payload: Dict[str, Any] = {
        "signal_id": "sig-1",
        "symbol": "EURUSD",
        "direction": "long",
        "volume": 0.05,
        "price": 1.1,
        "stop_loss": 1.0956,
        "take_profit": 1.105,
        "risk_pct": 0.25,
        "risk_amount": 25.0,
        "stop_distance": 0.0044,
        "atr": 0.002,
        "correlation_group": "EURUSD_MAJOR",
        "comment": "quant_cross",
        "magic": 20251223,
    }
    payload.update(overrides)
    return OrderIntent(**payload)


# ------------------------------------------------------------------ dry run
def test_dryrun_records_the_intent_and_sends_nothing():
    adapter = DryRunExecutionAdapter()
    intent = _intent()
    result = adapter.execute(intent)

    assert result.ok is True
    assert result.mode == "dryrun"
    assert "DRY RUN" in result.detail
    assert adapter.intents == [intent]
    assert len(adapter.results) == 1


def test_dryrun_writes_a_jsonl_log(tmp_path):
    log_file = tmp_path / "dryrun.jsonl"
    adapter = DryRunExecutionAdapter(log_path=log_file)
    adapter.execute(_intent())

    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["mode"] == "dryrun"
    assert record["intent"]["volume"] == 0.05
    assert record["intent"]["stop_loss"] == 1.0956


# -------------------------------------------------------------------- sizing
def test_sizing_uses_risk_budget_over_stop_distance():
    from quant_cross.config import InstrumentProfile

    profile = InstrumentProfile(
        symbol="EURUSD",
        tick_size=0.00001,
        contract_size=100000,
        value_per_point=1.0,
        min_volume=0.01,
        volume_step=0.01,
        atr=0.002,
    )
    # 25 USD risk / (440 ticks * 1 USD) = 0.0568 -> 0.05 lots
    volume = compute_volume(risk_amount=25.0, stop_distance=0.0044, profile=profile)
    assert volume == pytest.approx(0.05)


def test_sizing_rejects_volume_below_minimum():
    from quant_cross.config import InstrumentProfile
    from quant_cross.errors import ExecutionError

    profile = InstrumentProfile(symbol="EURUSD", atr=0.002)
    with pytest.raises(ExecutionError):
        compute_volume(risk_amount=0.1, stop_distance=0.0044, profile=profile)


# ---------------------------------------------------------------------- mt5
# ACCOUNT_TRADE_MODE_* of the MetaTrader5 API
TRADE_MODE_DEMO = 0
TRADE_MODE_CONTEST = 1
TRADE_MODE_REAL = 2


class FakeAccount:
    def __init__(
        self,
        trade_mode: int = TRADE_MODE_DEMO,
        server: str = "MetaQuotes-Demo",
        login: int = 12345,
    ):
        self._trade_mode = trade_mode
        self._server = server
        self._login = login

    def get_account_info(self) -> Dict[str, Any]:
        return {
            "login": self._login,
            "trade_mode": self._trade_mode,
            "equity": 10000.0,
            "server": self._server,
        }

    def get_equity(self) -> float:
        return 10000.0


class FakeClient:
    def __init__(
        self,
        trade_mode: int = TRADE_MODE_DEMO,
        server: str = "MetaQuotes-Demo",
        login: int = 12345,
    ):
        self.account = FakeAccount(trade_mode, server, login)
        self.connected = False
        self.disconnected = False

    def connect(self) -> bool:
        self.connected = True
        return True

    def disconnect(self) -> bool:
        self.disconnected = True
        return True


def _mt5_config(config_dict, **execution_overrides):
    config_dict["execution"] = {"mode": "demo", **execution_overrides}
    return config_from_dict(config_dict)


def test_mt5_adapter_refuses_a_real_account(config_dict):
    config = _mt5_config(config_dict)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(trade_mode=TRADE_MODE_REAL, server="Broker-Server"),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    with pytest.raises(ExecutionGuardError) as excinfo:
        adapter.start()
    assert "REAL account" in str(excinfo.value)


def test_mt5_adapter_refuses_a_contest_account_with_its_own_message(config_dict):
    config = _mt5_config(config_dict)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(
            trade_mode=TRADE_MODE_CONTEST, server="Contest-Server"
        ),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    with pytest.raises(ExecutionGuardError) as excinfo:
        adapter.start()
    assert "CONTEST account" in str(excinfo.value)


def test_mt5_adapter_allows_the_demo_account(config_dict, monkeypatch):
    # ACCOUNT_TRADE_MODE_DEMO is 0 - the MetaQuotes-Demo account reports it
    monkeypatch.delenv("LOGIN", raising=False)
    config = _mt5_config(config_dict)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(
            trade_mode=TRADE_MODE_DEMO, server="MetaQuotes-Demo"
        ),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    adapter.start()
    adapter.stop()


def test_mt5_adapter_refuses_an_account_other_than_the_configured_one(config_dict, monkeypatch):
    monkeypatch.setenv("LOGIN", "999")
    config = _mt5_config(config_dict)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(trade_mode=TRADE_MODE_DEMO),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    with pytest.raises(ExecutionGuardError) as excinfo:
        adapter.start()
    assert "different account" in str(excinfo.value)


def test_mt5_adapter_refuses_contest_accounts(config_dict):
    config = _mt5_config(config_dict)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(
            trade_mode=TRADE_MODE_CONTEST, server="Contest-Server"
        ),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    with pytest.raises(ExecutionGuardError):
        adapter.start()


def test_mt5_adapter_refuses_live_without_acknowledgement(config_dict):
    config = _mt5_config(config_dict, live=True, i_understand_live_risk=False)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    with pytest.raises(ExecutionGuardError) as excinfo:
        adapter.start()
    assert "i_understand_live_risk" in str(excinfo.value)


def test_mt5_adapter_refuses_live_with_acknowledgement_but_no_authorization(config_dict):
    config = _mt5_config(config_dict, live=True, i_understand_live_risk=True)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    with pytest.raises(ExecutionGuardError) as excinfo:
        adapter.start()
    assert "written owner authorization" in str(excinfo.value)


def test_mt5_adapter_refuses_live_authorization_file_without_the_marker(config_dict, tmp_path):
    authorization = tmp_path / "live_authorization.txt"
    authorization.write_text("not a signed authorization", encoding="utf-8")
    config = _mt5_config(
        config_dict,
        live=True,
        i_understand_live_risk=True,
        live_authorization_file=str(authorization),
    )
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    with pytest.raises(ExecutionGuardError) as excinfo:
        adapter.start()
    assert "AUTHORIZED_FOR_LIVE_TRADING" in str(excinfo.value)


def test_mt5_adapter_passes_the_live_triple_gate_with_written_authorization(config_dict, tmp_path):
    authorization = tmp_path / "live_authorization.txt"
    authorization.write_text("AUTHORIZED_FOR_LIVE_TRADING" + NEWLINE_MARKER, encoding="utf-8")
    config = _mt5_config(
        config_dict,
        live=True,
        i_understand_live_risk=True,
        live_authorization_file=str(authorization),
    )
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(trade_mode=TRADE_MODE_DEMO),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    adapter.start()
    adapter.stop()


def test_mt5_adapter_starts_on_a_demo_account_and_sends_the_order(config_dict):
    config = _mt5_config(config_dict)
    sent: List[Any] = []

    def sender(adapter, intent):
        sent.append(intent)
        return {"success": True, "message": "BUY 0.05 EURUSD success", "data": {"order": 7}}

    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(),
        order_sender=sender,
    )
    adapter.start()
    result = adapter.execute(_intent())

    assert result.ok is True
    assert result.mode == "mt5"
    assert len(sent) == 1
    assert sent[0].volume == 0.05
    assert sent[0].stop_loss == 1.0956
    adapter.stop()


def test_mt5_adapter_reports_a_rejected_order(config_dict):
    config = _mt5_config(config_dict)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(),
        order_sender=lambda adapter, intent: {"success": False, "message": "Invalid volume"},
    )
    adapter.start()
    result = adapter.execute(_intent())
    assert result.ok is False
    assert "Invalid volume" in result.detail


def test_mt5_adapter_refuses_to_execute_before_start(config_dict):
    config = _mt5_config(config_dict)
    adapter = MT5ExecutionAdapter(
        config=config,
        client_factory=lambda cfg: FakeClient(),
        order_sender=lambda adapter, intent: {"success": True, "message": "ok"},
    )
    from quant_cross.errors import ExecutionError

    with pytest.raises(ExecutionError):
        adapter.execute(_intent())

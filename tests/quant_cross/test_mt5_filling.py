"""Filling mode resolution and the AutoTrading error (mocked, offline)."""

from __future__ import annotations

import sys
import types

import pytest

from quant_cross.config import config_from_dict
from quant_cross.errors import ExecutionError
from quant_cross.execution.mt5 import MT5ExecutionAdapter, resolve_filling_modes


class FakeResult:
    def __init__(self, retcode, **kwargs):
        self.retcode = retcode
        self.order = kwargs.get("order", 1)
        self.deal = kwargs.get("deal", 2)
        self.price = kwargs.get("price", 1.0702)
        self.volume = kwargs.get("volume", 0.56)
        self.comment = kwargs.get("comment", "")


def _fake_mt5(*, filling_mode=1, results=None, symbol="EURUSD"):
    module = types.ModuleType("MetaTrader5")
    module.ORDER_FILLING_FOK = 0
    module.ORDER_FILLING_IOC = 1
    module.ORDER_FILLING_RETURN = 2
    module.TRADE_ACTION_DEAL = 1
    module.ORDER_TYPE_BUY = 0
    module.ORDER_TYPE_SELL = 1
    module.POSITION_TYPE_BUY = 0

    class SymbolInfo:
        def __init__(self):
            self.filling_mode = filling_mode
            self.symbol = symbol

    module.symbol_info = lambda name: SymbolInfo()
    module.symbol_info_tick = lambda name: types.SimpleNamespace(bid=1.07020, ask=1.07023)
    module.last_error = lambda: (0, "Success")

    calls = []

    def order_send(request):
        calls.append(dict(request))
        if results:
            return results.pop(0)
        return FakeResult(10009)

    module.order_send = order_send
    module._calls = calls
    module.positions_get = lambda ticket=None: []
    return module


def _intent():
    from quant_cross.execution.base import OrderIntent

    return OrderIntent(
        signal_id="sig-1",
        symbol="EURUSD",
        direction="long",
        volume=0.56,
        price=1.07022,
        stop_loss=1.06582,
        take_profit=1.07522,
        risk_pct=0.25,
        risk_amount=250.0,
        stop_distance=0.0044,
        atr=0.002,
        correlation_group="EURUSD_MAJOR",
    )


def test_only_fok_is_offered_when_the_symbol_supports_only_fok(monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", _fake_mt5(filling_mode=1))
    modes = resolve_filling_modes("EURUSD")
    assert [name for name, _ in modes] == ["FOK"]


def test_the_filling_mask_decides_the_candidates(monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", _fake_mt5(filling_mode=2))
    assert [name for name, _ in resolve_filling_modes("EURUSD")] == ["IOC"]

    monkeypatch.setitem(sys.modules, "MetaTrader5", _fake_mt5(filling_mode=4))
    assert [name for name, _ in resolve_filling_modes("EURUSD")] == ["RETURN"]

    monkeypatch.setitem(sys.modules, "MetaTrader5", _fake_mt5(filling_mode=3))
    assert [name for name, _ in resolve_filling_modes("EURUSD")] == ["FOK", "IOC"]


def test_the_filling_mode_is_not_tested_with_the_order_constants(monkeypatch):
    # ORDER_FILLING_FOK is 0 - a bit test against it would never match
    module = _fake_mt5(filling_mode=1)
    monkeypatch.setitem(sys.modules, "MetaTrader5", module)
    modes = resolve_filling_modes("EURUSD")
    assert modes == [("FOK", module.ORDER_FILLING_FOK)]
    assert modes[0][1] == 0  # the enum value is 0, the mask bit is 1


def test_an_unknown_mask_falls_back_to_the_common_modes(monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", _fake_mt5(filling_mode=0))
    assert [name for name, _ in resolve_filling_modes("EURUSD")] == ["FOK", "RETURN", "IOC"]


def test_the_order_is_sent_with_the_resolved_filling_mode(monkeypatch, config_dict):
    module = _fake_mt5(filling_mode=1)
    monkeypatch.setitem(sys.modules, "MetaTrader5", module)
    config = config_from_dict(config_dict)
    adapter = MT5ExecutionAdapter(config=config)

    response = adapter._send_order(_intent())

    assert response["success"] is True
    assert response["filling"] == "FOK"
    assert module._calls[0]["type_filling"] == module.ORDER_FILLING_FOK
    assert module._calls[0]["sl"] == 1.06582
    assert module._calls[0]["tp"] == 1.07522
    assert module._calls[0]["volume"] == 0.56


def test_an_unsupported_filling_mode_downgrades_to_the_next_one(monkeypatch, config_dict):
    module = _fake_mt5(filling_mode=0, results=[FakeResult(10030), FakeResult(10009)])
    monkeypatch.setitem(sys.modules, "MetaTrader5", module)
    config = config_from_dict(config_dict)
    adapter = MT5ExecutionAdapter(config=config)

    response = adapter._send_order(_intent())

    assert response["success"] is True
    assert response["filling"] == "RETURN"
    assert [call["type_filling"] for call in module._calls] == [
        module.ORDER_FILLING_FOK,
        module.ORDER_FILLING_RETURN,
    ]
    assert response["attempts"][0]["retcode"] == 10030


def test_auto_trading_disabled_gives_a_readable_error(monkeypatch, config_dict):
    module = _fake_mt5(filling_mode=1, results=[FakeResult(10027)])
    monkeypatch.setitem(sys.modules, "MetaTrader5", module)
    config = config_from_dict(config_dict)
    adapter = MT5ExecutionAdapter(config=config)

    with pytest.raises(ExecutionError) as excinfo:
        adapter._send_order(_intent())

    message = str(excinfo.value)
    assert "10027" in message
    assert "Algo Trading" in message
    assert "not retried" in message
    # it must not be retried with another filling mode
    assert len(module._calls) == 1


# --------------------------------------------------------------- account guard
def test_the_trade_mode_constants_are_read_from_the_package():
    from quant_cross.execution.mt5 import trade_mode_constants

    demo, contest, real = trade_mode_constants()
    assert (demo, contest, real) == (0, 1, 2)


def test_only_the_demo_account_is_accepted():
    from quant_cross.execution.mt5 import demo_account_error

    assert demo_account_error(0, "MetaQuotes-Demo", 1) is None

    contest = demo_account_error(1, "Contest-Server", 1)
    assert contest is not None and "CONTEST account" in contest

    real = demo_account_error(2, "Broker-Server", 1)
    assert real is not None and "REAL account" in real

    unknown = demo_account_error(7, "Broker-Server", 1)
    assert unknown is not None and "unknown trade_mode" in unknown

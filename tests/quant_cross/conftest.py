"""Shared fixtures for the quant_cross tests.

Everything here is offline: no network, no MetaTrader terminal, no LLM.
"""

from __future__ import annotations

import copy
import os
import sys
from typing import Any, Dict

import pytest

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from quant_cross.config import config_from_dict  # noqa: E402
from quant_cross.schema import Strategy  # noqa: E402

BASE_SIGNAL: Dict[str, Any] = {
    "signal_id": "sig-a",
    "symbol": "EURUSD",
    "timeframe": "H1",
    "direction": "long",
    "entry_rules": "close above the 20 EMA",
    "sl_atr_mult": 2.0,
    "tp_atr_mult": 2.5,
    "valid_until": 12,
    "time_stop_bars": 8,
    "invalidation_condition": "close below the 50 EMA",
    "prohibited_windows": ["ECB release"],
    "correlation_group": "EURUSD_MAJOR",
    "confidence": 0.7,
    "rationale": "trend continuation above the 20 EMA with compressed volatility",
    "data_asof": "2026-12-23T09:00:00Z",
    "instrument_meta_ref": "EURUSD",
    "mode": "dryrun",
}


def signal_payload(**overrides: Any) -> Dict[str, Any]:
    """A valid signal payload with the given fields replaced."""
    payload = copy.deepcopy(BASE_SIGNAL)
    payload.update(overrides)
    return payload


def make_strategy(**overrides: Any) -> Strategy:
    """A validated :class:`Strategy` with the given fields replaced."""
    return Strategy.model_validate(signal_payload(**overrides))


BASE_CONFIG: Dict[str, Any] = {
    "general": {
        "symbol": "EURUSD",
        "timeframe": "H1",
        "log_dir": "logs",
        "asof": "2026-12-23T10:00:00Z",
    },
    "llm": {
        "gpt": {"provider": "mock", "mock_response": "{}"},
        "deepseek": {"provider": "mock", "mock_response": "{}"},
    },
    "risk": {},
    "cross": {},
    "execution": {"mode": "dryrun"},
    "account": {"equity": 10000.0},
    "breaker": {"enabled": True, "state_file": "logs/breaker_state.json"},
    "demo_gate": {"enabled": True, "stats_dir": "logs/quant_cross"},
    "instruments": {
        "EURUSD": {
            "symbol": "EURUSD",
            "tick_size": 0.00001,
            "contract_size": 100000,
            "value_per_point": 1.0,
            "min_volume": 0.01,
            "volume_step": 0.01,
            "digits": 5,
            "atr": 0.002,
            "entry_price": 1.1,
        }
    },
}


@pytest.fixture(autouse=True)
def clean_mt5_env(monkeypatch):
    """Keep the suite hermetic: no ambient broker credentials."""
    for name in ("LOGIN", "PASSWORD", "SERVER", "MT5_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def config_dict() -> Dict[str, Any]:
    return copy.deepcopy(BASE_CONFIG)


@pytest.fixture
def config(config_dict):
    return config_from_dict(config_dict)

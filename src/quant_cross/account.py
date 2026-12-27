"""Account state providers.

The risk engine needs an equity number and the current loss counters. In
dry-run those come from the configuration file (plus the in-memory portfolio
tracker); in demo mode they are read from the MetaTrader 5 terminal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional, Protocol

from .config import AppConfig
from .portfolio import PortfolioState


@dataclass
class AccountState:
    """Snapshot handed to the risk engine."""

    equity: float
    open_positions: int = 0
    open_risk_pct: float = 0.0
    open_correlation_groups: List[str] = field(default_factory=list)
    daily_loss_pct: float = 0.0
    weekly_loss_pct: float = 0.0
    monthly_drawdown_pct: float = 0.0

    def to_log_dict(self) -> dict:
        return {
            "equity": self.equity,
            "open_positions": self.open_positions,
            "open_risk_pct": self.open_risk_pct,
            "open_correlation_groups": list(self.open_correlation_groups),
            "daily_loss_pct": self.daily_loss_pct,
            "weekly_loss_pct": self.weekly_loss_pct,
            "monthly_drawdown_pct": self.monthly_drawdown_pct,
        }


class AccountStateProvider(Protocol):
    """Anything that can report the current account state."""

    def get_state(self, portfolio: PortfolioState) -> AccountState:
        ...


class StaticAccountStateProvider:
    """Account numbers taken from the config file (dry-run mode)."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def get_state(self, portfolio: PortfolioState) -> AccountState:
        account = self.config.account
        return AccountState(
            equity=account.equity,
            open_positions=account.open_positions + portfolio.open_positions,
            open_risk_pct=account.open_risk_pct + portfolio.open_risk_pct,
            open_correlation_groups=list(account.open_correlation_groups)
            + portfolio.correlation_groups(),
            daily_loss_pct=account.daily_loss_pct,
            weekly_loss_pct=account.weekly_loss_pct,
            monthly_drawdown_pct=account.monthly_drawdown_pct,
        )


class MT5AccountStateProvider:
    """Equity from the terminal, the rest from the in-memory tracker."""

    def __init__(self, client: Any, config: AppConfig) -> None:
        self.client = client
        self.config = config

    def get_state(self, portfolio: PortfolioState) -> AccountState:
        account = self.config.account
        equity = account.equity
        try:
            equity = float(self.client.account.get_equity())
        except Exception:
            # Keep the configured equity when the terminal cannot be read.
            pass
        return AccountState(
            equity=equity,
            open_positions=account.open_positions + portfolio.open_positions,
            open_risk_pct=account.open_risk_pct + portfolio.open_risk_pct,
            open_correlation_groups=list(account.open_correlation_groups)
            + portfolio.correlation_groups(),
            daily_loss_pct=account.daily_loss_pct,
            weekly_loss_pct=account.weekly_loss_pct,
            monthly_drawdown_pct=account.monthly_drawdown_pct,
        )

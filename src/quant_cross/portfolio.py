"""In-memory portfolio state.

Tracks what the engine already has open so that the risk limits
(``max_open_positions``, ``max_open_risk_pct``, correlation groups) and the
idempotency of ``signal_id`` can be enforced across rounds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .execution.base import OrderIntent


@dataclass
class OpenPosition:
    signal_id: str
    symbol: str
    direction: str
    volume: float
    risk_pct: float
    risk_amount: float
    correlation_group: str


@dataclass
class PortfolioState:
    """Open positions plus the set of already executed signal ids."""

    positions: List[OpenPosition] = field(default_factory=list)
    executed_signals: Dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------- accessors
    @property
    def open_positions(self) -> int:
        return len(self.positions)

    @property
    def open_risk_pct(self) -> float:
        return sum(position.risk_pct for position in self.positions)

    @property
    def open_risk_amount(self) -> float:
        return sum(position.risk_amount for position in self.positions)

    def correlation_groups(self) -> List[str]:
        return [position.correlation_group for position in self.positions]

    def already_executed(self, signal_id: str) -> bool:
        return signal_id in self.executed_signals

    # --------------------------------------------------------------- mutators
    def register(self, intent: OrderIntent) -> None:
        """Remember an executed intent (idempotency + open risk bookkeeping)."""
        self.executed_signals[intent.signal_id] = intent.symbol
        self.positions.append(
            OpenPosition(
                signal_id=intent.signal_id,
                symbol=intent.symbol,
                direction=intent.direction,
                volume=intent.volume,
                risk_pct=intent.risk_pct,
                risk_amount=intent.risk_amount,
                correlation_group=intent.correlation_group,
            )
        )

    def close_signal(self, signal_id: str) -> Optional[OpenPosition]:
        """Remove a position by signal id (used by the stats/ops tooling)."""
        for position in list(self.positions):
            if position.signal_id == signal_id:
                self.positions.remove(position)
                return position
        return None

"""Execution adapter interface.

An adapter receives a fully validated :class:`OrderIntent` and is the only
place in the package that is allowed to talk to a broker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from ..errors import ExecutionError


@dataclass
class OrderIntent:
    """Everything needed to place one order - and nothing more.

    ``signal_id`` is the idempotency key: an intent that was already executed
    must never be sent twice.
    """

    signal_id: str
    symbol: str
    direction: str
    volume: float
    price: float
    stop_loss: Optional[float]
    take_profit: Optional[float]
    risk_pct: float
    risk_amount: float
    stop_distance: float
    atr: float
    correlation_group: str
    comment: str = "quant_cross"
    magic: int = 0
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def order_type(self) -> str:
        return "BUY" if self.direction == "long" else "SELL"

    def to_log_dict(self) -> dict:
        return {
            "signal_id": self.signal_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "order_type": self.order_type,
            "volume": self.volume,
            "price": self.price,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "risk_pct": self.risk_pct,
            "risk_amount": self.risk_amount,
            "stop_distance": self.stop_distance,
            "atr": self.atr,
            "correlation_group": self.correlation_group,
            "comment": self.comment,
            "magic": self.magic,
            "meta": dict(self.meta),
        }


@dataclass
class ExecutionResult:
    """Outcome of one execution attempt."""

    ok: bool
    mode: str
    detail: str
    intent: Optional[OrderIntent] = None
    response: Optional[Dict[str, Any]] = None

    def to_log_dict(self) -> dict:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "detail": self.detail,
            "intent": self.intent.to_log_dict() if self.intent else None,
            "response": self.response,
        }


class ExecutionAdapter:
    """Base class for the execution adapters."""

    mode = "base"

    def start(self) -> None:
        """Prepare the adapter (connect, check guards)."""

    def stop(self) -> None:
        """Release whatever :meth:`start` acquired."""

    def execute(self, intent: OrderIntent) -> ExecutionResult:
        raise ExecutionError(f"{type(self).__name__} does not implement execute()")

    def resolve_outcomes(self, current_price: float) -> list:
        """Close open paper trades that hit their stop or target.

        Adapters that do not track paper trades (the MT5 adapter reads the
        real position history) return an empty list.
        """
        return []

"""Dry-run execution adapter.

It records what *would* have been sent and never touches the network.
Paper trades are tracked so that a later price can close them (win / loss),
which is what feeds the win rate and expectancy statistics.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

from .base import ExecutionAdapter, ExecutionResult, OrderIntent


class DryRunExecutionAdapter(ExecutionAdapter):
    """Collect order intents instead of sending them."""

    mode = "dryrun"

    def __init__(self, *, log_path: Optional[str | Path] = None) -> None:
        self.log_path = Path(log_path) if log_path else None
        self.intents: List[OrderIntent] = []
        self.results: List[ExecutionResult] = []
        self.pending: List[OrderIntent] = []
        self.closures: List[Dict[str, object]] = []

    def execute(self, intent: OrderIntent) -> ExecutionResult:
        """Record the intent locally and report a simulated fill."""
        self.intents.append(intent)
        self.pending.append(intent)
        result = ExecutionResult(
            ok=True,
            mode=self.mode,
            detail=(
                f"DRY RUN - no order sent: {intent.order_type} {intent.volume} {intent.symbol} "
                f"@ {intent.price} sl={intent.stop_loss} tp={intent.take_profit}"
            ),
            intent=intent,
            response={"simulated": True, "intent": intent.to_log_dict()},
        )
        self.results.append(result)
        self._append_log(intent, result)
        return result

    def resolve_outcomes(self, current_price: float) -> List[Dict[str, object]]:
        """Close the paper trades that hit their stop or their target.

        A price that touches the stop *and* the target is counted as a loss:
        the intrabar order is unknown, so the engine assumes the worst case.

        Args:
            current_price: the price observed for this round.

        Returns:
            list: one closure record per closed paper trade.
        """
        closures: List[Dict[str, object]] = []
        for intent in list(self.pending):
            if intent.stop_loss is None or intent.take_profit is None:
                continue
            if intent.direction == "long":
                hit_stop = current_price <= intent.stop_loss
                hit_target = current_price >= intent.take_profit
            else:
                hit_stop = current_price >= intent.stop_loss
                hit_target = current_price <= intent.take_profit

            if not (hit_stop or hit_target):
                continue

            status = "loss" if hit_stop else "win"
            r_multiple = (
                -1.0
                if hit_stop
                else (
                    (intent.take_profit - intent.price) / intent.stop_distance
                    if intent.stop_distance
                    else 0.0
                )
            )
            closure: Dict[str, object] = {
                "kind": "closure",
                "signal_id": intent.signal_id,
                "symbol": intent.symbol,
                "direction": intent.direction,
                "status": status,
                "r_multiple": r_multiple,
                "price": current_price,
                "models": list(intent.meta.get("models", [])),
            }
            closures.append(closure)
            self.closures.append(closure)
            self.pending.remove(intent)
        return closures

    def _append_log(self, intent: OrderIntent, result: ExecutionResult) -> None:
        if self.log_path is None:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(result.to_log_dict(), ensure_ascii=False) + "\n")

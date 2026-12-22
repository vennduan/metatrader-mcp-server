"""Monthly drawdown breaker.

When the monthly drawdown limit is hit, the breaker trips and writes a state
file. The file is only cleared by a human (edit ``tripped`` to ``false`` or
delete the file) - restarting the process must not silently re-arm trading.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from .config import BreakerConfig
from .errors import ExecutionGuardError


@dataclass
class BreakerState:
    tripped: bool = False
    reason: str = ""
    tripped_at: str = ""

    def to_log_dict(self) -> Dict[str, Any]:
        return {"tripped": self.tripped, "reason": self.reason, "tripped_at": self.tripped_at}


class Breaker:
    """File backed breaker state."""

    def __init__(self, config: BreakerConfig) -> None:
        self.config = config
        self.path = Path(config.state_file)

    # ------------------------------------------------------------------ state
    def load(self) -> BreakerState:
        if not self.path.exists():
            return BreakerState()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return BreakerState(tripped=True, reason="breaker state file is unreadable")
        return BreakerState(
            tripped=bool(data.get("tripped", False)),
            reason=str(data.get("reason", "")),
            tripped_at=str(data.get("tripped_at", "")),
        )

    def save(self, state: BreakerState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(state.to_log_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ----------------------------------------------------------------- checks
    def is_tripped(self) -> bool:
        return self.load().tripped

    def trip(self, reason: str) -> BreakerState:
        """Trip the breaker and persist the state."""
        state = BreakerState(
            tripped=True,
            reason=reason,
            tripped_at=datetime.now(timezone.utc).isoformat(),
        )
        self.save(state)
        return state

    def reset(self) -> None:
        """Manual reset - only ever called by a human, not by the engine."""
        self.save(BreakerState())

    def require_clear(self, *, context: str) -> None:
        """Raise when the breaker is tripped.

        Raises:
            ExecutionGuardError: the breaker is tripped; a human must review
                and clear the state file.
        """
        state = self.load()
        if state.tripped:
            raise ExecutionGuardError(
                f"breaker is tripped ({state.reason}) - a human must review and clear "
                f"{self.path} before {context} may run again"
            )

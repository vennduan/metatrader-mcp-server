"""Position sizing - owned by the engine, never by the model.

``size = risk_budget / stop_distance``

The stop distance comes from the wider of the two model stops expressed in
ATR multiples, the ATR and the contract specification come from the engine
side instrument profile.
"""

from __future__ import annotations

import math

from .config import InstrumentProfile
from .errors import ExecutionError


def compute_volume(*, risk_amount: float, stop_distance: float, profile: InstrumentProfile) -> float:
    """Convert a risk budget in account currency into a lot size.

    Args:
        risk_amount: maximum loss in account currency.
        stop_distance: price distance between entry and stop.
        profile: engine side instrument profile.

    Returns:
        float: volume in lots, rounded down to the broker volume step.

    Raises:
        ExecutionError: when the stop distance is invalid or the computed
            volume is below the minimum tradable volume.
    """
    if stop_distance is None or stop_distance <= 0:
        raise ExecutionError("stop distance must be greater than zero")
    if risk_amount <= 0:
        raise ExecutionError("risk budget must be greater than zero")
    if profile.tick_size <= 0 or profile.value_per_point <= 0:
        raise ExecutionError("invalid instrument profile for position sizing")

    ticks = stop_distance / profile.tick_size
    value_per_lot = ticks * profile.value_per_point
    if value_per_lot <= 0:
        raise ExecutionError("invalid contract specification for position sizing")

    raw_volume = risk_amount / value_per_lot
    steps = math.floor(raw_volume / profile.volume_step + 1e-9)
    volume = round(steps * profile.volume_step, 8)

    if volume < profile.min_volume:
        raise ExecutionError(
            f"computed volume {volume} is below the minimum tradable volume {profile.min_volume}"
        )
    return volume

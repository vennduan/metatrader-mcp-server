"""Risk engine.

Every limit comes from the configuration file and every check is a pure
function of (signal, account state, limits) so that it can be unit tested
without any broker, network or LLM.

Limits enforced (defaults from the trading desk mandate):

* ``risk_per_trade_pct``             - 0.25 % of equity risked on one trade
* ``max_daily_loss_pct``             - 1.0 % - stop for the day
* ``max_weekly_loss_pct``            - 2.0 %
* ``max_monthly_drawdown_pct``       - 4.0 % - trips the breaker
* ``max_open_positions``             - 3 concurrent positions
* ``max_open_risk_pct``              - 1.5 % aggregated open risk
* ``max_positions_per_correlation_group`` - 1
* ``min_confidence``                 - 0.6, below that a model abstains
* ``max_trades_per_round``           - 1 trigger per round

The position size is never taken from the model: it is always
``risk_per_trade_pct`` of equity divided by the stop distance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

from .config import RiskConfig
from .schema import Strategy


@dataclass
class RiskRule:
    """One limit and its outcome for the current round."""

    name: str
    passed: bool
    detail: str

    def to_log_dict(self) -> dict:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class RiskContext:
    """Account snapshot the limits are evaluated against."""

    equity: float
    open_positions: int = 0
    open_risk_pct: float = 0.0
    open_correlation_groups: List[str] = field(default_factory=list)
    daily_loss_pct: float = 0.0
    weekly_loss_pct: float = 0.0
    monthly_drawdown_pct: float = 0.0
    trades_this_round: int = 0


@dataclass
class RiskDecision:
    """Result of the risk evaluation."""

    allowed: bool
    rules: List[RiskRule] = field(default_factory=list)
    risk_pct: float = 0.0
    risk_amount: float = 0.0
    reason: str = ""

    @property
    def failed_rules(self) -> List[RiskRule]:
        return [rule for rule in self.rules if not rule.passed]

    def to_log_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "risk_pct": self.risk_pct,
            "risk_amount": self.risk_amount,
            "reason": self.reason,
            "rules": [rule.to_log_dict() for rule in self.rules],
        }


def _loss_rule(
    name: str,
    used_pct: float,
    trade_pct: float,
    max_pct: float,
) -> RiskRule:
    projected = used_pct + trade_pct
    passed = used_pct < max_pct and projected <= max_pct + 1e-9
    return RiskRule(
        name,
        passed,
        f"used={used_pct:.4f}% + trade={trade_pct:.4f}% vs max={max_pct:.4f}%",
    )


def evaluate(
    signal: Strategy,
    context: RiskContext,
    limits: RiskConfig,
) -> RiskDecision:
    """Evaluate every risk limit for ``signal``.

    Args:
        signal: the (already cross validated) strategy.
        context: current account state.
        limits: configured limits.

    Returns:
        RiskDecision: allowed flag, per rule details and the risk budget of
        the trade in account currency.
    """
    rules: List[RiskRule] = []
    trade_pct = limits.risk_per_trade_pct

    # 1. confidence (a model below the threshold abstains) ------------------
    confidence = signal.confidence
    confidence_ok = confidence is not None and confidence >= limits.min_confidence
    rules.append(
        RiskRule(
            "min_confidence",
            confidence_ok,
            f"confidence={confidence} vs min={limits.min_confidence}",
        )
    )

    # 2. concurrent positions ------------------------------------------------
    positions_ok = context.open_positions < limits.max_open_positions
    rules.append(
        RiskRule(
            "max_open_positions",
            positions_ok,
            f"open_positions={context.open_positions} vs max={limits.max_open_positions}",
        )
    )

    # 3. aggregated open risk ------------------------------------------------
    open_risk_ok = context.open_risk_pct + trade_pct <= limits.max_open_risk_pct + 1e-9
    rules.append(
        RiskRule(
            "max_open_risk",
            open_risk_ok,
            f"open_risk={context.open_risk_pct:.4f}% + trade={trade_pct:.4f}% "
            f"vs max={limits.max_open_risk_pct:.4f}%",
        )
    )

    # 4. correlation group ----------------------------------------------------
    group = signal.correlation_group
    same_group = context.open_correlation_groups.count(group)
    group_ok = same_group < limits.max_positions_per_correlation_group
    rules.append(
        RiskRule(
            "correlation_group",
            group_ok,
            f"correlation_group={group} open={same_group} "
            f"vs max={limits.max_positions_per_correlation_group}",
        )
    )

    # 5. daily / weekly / monthly loss limits --------------------------------
    rules.append(_loss_rule("max_daily_loss", context.daily_loss_pct, trade_pct, limits.max_daily_loss_pct))
    rules.append(
        _loss_rule("max_weekly_loss", context.weekly_loss_pct, trade_pct, limits.max_weekly_loss_pct)
    )
    rules.append(
        _loss_rule(
            "max_monthly_drawdown",
            context.monthly_drawdown_pct,
            trade_pct,
            limits.max_monthly_drawdown_pct,
        )
    )

    # 6. trades per round ------------------------------------------------------
    round_ok = context.trades_this_round < limits.max_trades_per_round
    rules.append(
        RiskRule(
            "max_trades_per_round",
            round_ok,
            f"trades_this_round={context.trades_this_round} vs max={limits.max_trades_per_round}",
        )
    )

    failed = [rule for rule in rules if not rule.passed]
    allowed = not failed
    risk_amount = context.equity * trade_pct / 100.0
    reason = "all limits passed" if allowed else "; ".join(rule.detail for rule in failed)

    return RiskDecision(
        allowed=allowed,
        rules=rules,
        risk_pct=trade_pct,
        risk_amount=risk_amount,
        reason=reason,
    )

"""Risk engine tests - one boundary case and one violation per limit."""

from __future__ import annotations

import pytest

from conftest import make_strategy
from quant_cross.config import RiskConfig
from quant_cross.risk import RiskContext, evaluate

LIMITS = RiskConfig()


def _evaluate(**context_kwargs):
    context = RiskContext(equity=10000.0, **context_kwargs)
    return evaluate(make_strategy(), context, LIMITS)


def _rule(decision, name):
    return next(rule for rule in decision.rules if rule.name == name)


# ------------------------------------------------------------------ baseline
def test_baseline_decision_is_allowed():
    decision = _evaluate()
    assert decision.allowed is True
    assert decision.risk_amount == pytest.approx(25.0)  # 0.25 % of 10000
    assert decision.risk_pct == 0.25


# ------------------------------------------------------------- min confidence
def test_min_confidence_boundary_passes():
    decision = evaluate(make_strategy(confidence=0.6), RiskContext(equity=10000.0), LIMITS)
    assert _rule(decision, "min_confidence").passed is True
    assert decision.allowed is True


def test_min_confidence_violation_blocks():
    decision = evaluate(make_strategy(confidence=0.59), RiskContext(equity=10000.0), LIMITS)
    assert _rule(decision, "min_confidence").passed is False
    assert decision.allowed is False


def test_missing_confidence_blocks():
    decision = evaluate(make_strategy(confidence=None), RiskContext(equity=10000.0), LIMITS)
    assert _rule(decision, "min_confidence").passed is False


# ------------------------------------------------------------ open positions
def test_max_open_positions_boundary_passes():
    decision = _evaluate(open_positions=2)
    assert _rule(decision, "max_open_positions").passed is True


def test_max_open_positions_violation_blocks():
    decision = _evaluate(open_positions=3)
    assert _rule(decision, "max_open_positions").passed is False
    assert decision.allowed is False


# ---------------------------------------------------------------- open risk
def test_max_open_risk_boundary_passes():
    decision = _evaluate(open_risk_pct=1.25)
    assert _rule(decision, "max_open_risk").passed is True


def test_max_open_risk_violation_blocks():
    decision = _evaluate(open_risk_pct=1.3)
    assert _rule(decision, "max_open_risk").passed is False


# --------------------------------------------------------- correlation group
def test_correlation_group_one_open_blocks():
    decision = _evaluate(open_correlation_groups=["EURUSD_MAJOR"])
    assert _rule(decision, "correlation_group").passed is False  # 1 open == max 1


def test_correlation_group_other_group_passes():
    decision = _evaluate(open_correlation_groups=["GBPUSD_MAJOR"])
    assert _rule(decision, "correlation_group").passed is True
    assert decision.allowed is True


def test_correlation_group_violation_blocks():
    decision = _evaluate(open_correlation_groups=["EURUSD_MAJOR", "EURUSD_MAJOR"])
    assert _rule(decision, "correlation_group").passed is False
    assert decision.allowed is False


# ---------------------------------------------------------------- daily loss
def test_daily_loss_boundary_passes():
    decision = _evaluate(daily_loss_pct=0.75)
    assert _rule(decision, "max_daily_loss").passed is True


def test_daily_loss_violation_blocks():
    decision = _evaluate(daily_loss_pct=0.8)
    assert _rule(decision, "max_daily_loss").passed is False
    assert decision.allowed is False


# --------------------------------------------------------------- weekly loss
def test_weekly_loss_boundary_passes():
    decision = _evaluate(weekly_loss_pct=1.75)
    assert _rule(decision, "max_weekly_loss").passed is True


def test_weekly_loss_violation_blocks():
    decision = _evaluate(weekly_loss_pct=1.8)
    assert _rule(decision, "max_weekly_loss").passed is False


# ---------------------------------------------------------- monthly drawdown
def test_monthly_drawdown_boundary_passes():
    decision = _evaluate(monthly_drawdown_pct=3.75)
    assert _rule(decision, "max_monthly_drawdown").passed is True


def test_monthly_drawdown_violation_blocks():
    decision = _evaluate(monthly_drawdown_pct=3.8)
    assert _rule(decision, "max_monthly_drawdown").passed is False


# -------------------------------------------------------- trades per round
def test_trades_per_round_boundary_passes():
    decision = _evaluate(trades_this_round=0)
    assert _rule(decision, "max_trades_per_round").passed is True


def test_trades_per_round_violation_blocks():
    decision = _evaluate(trades_this_round=1)
    assert _rule(decision, "max_trades_per_round").passed is False
    assert decision.allowed is False

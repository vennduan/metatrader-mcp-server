"""The cross validation pipeline.

One round:

    two models -> strict JSON -> cross validation -> risk engine -> sizing
    -> execution adapter -> structured log record

Every step can veto the round. The log record always contains the two
strategies, the cross verdict, the risk decision and the execution result,
including the reasons why nothing was traded.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .account import AccountState, AccountStateProvider, StaticAccountStateProvider
from .breaker import Breaker
from .config import AppConfig
from .errors import ExecutionError, StrategyParseError
from .execution.base import ExecutionAdapter, ExecutionResult, OrderIntent
from .llm.base import LLMClient
from .portfolio import PortfolioState
from .pricing import FixedPriceProvider, PriceProvider
from .risk import RiskContext, RiskDecision, evaluate
from .schema import Strategy
from .sizing import compute_volume
from .strategies import StrategyBundle, generate_strategies
from .validation import CrossVerdict, adversarial_review, apply_review, cross_validate

Logger = Callable[[Dict[str, Any]], None]


def _now(config: AppConfig) -> datetime:
    if config.general.asof:
        from .validation import parse_timestamp

        parsed = parse_timestamp(config.general.asof)
        if parsed is not None:
            return parsed
    return datetime.now(timezone.utc)


@dataclass
class RoundResult:
    """Everything that happened in one round."""

    outcome: str
    record: Dict[str, Any] = field(default_factory=dict)

    def to_log_dict(self) -> Dict[str, Any]:
        return self.record


class QuantCrossPipeline:
    """Runs the cross validation / risk / execution loop."""

    def __init__(
        self,
        *,
        config: AppConfig,
        clients: Dict[str, LLMClient],
        adapter: ExecutionAdapter,
        price_provider: Optional[PriceProvider] = None,
        account_provider: Optional[AccountStateProvider] = None,
        portfolio: Optional[PortfolioState] = None,
        breaker: Optional[Breaker] = None,
        logger: Optional[Logger] = None,
        guard_info: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.clients = clients
        self.adapter = adapter
        self.price_provider = price_provider or FixedPriceProvider(config)
        self.account_provider = account_provider or StaticAccountStateProvider(config)
        self.portfolio = portfolio or PortfolioState()
        self.breaker = breaker or Breaker(config.breaker)
        self.logger = logger
        self.guard_info = guard_info
        self.round_index = 0

    # ------------------------------------------------------------------ round
    def run_round(self) -> RoundResult:
        """Run one full round and return the structured result."""
        self.round_index += 1
        general = self.config.general
        record: Dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "round": self.round_index,
            "mode": self.config.execution.mode,
            "symbol": general.symbol,
            "timeframe": general.timeframe,
            "strategies": {},
            "cross": None,
            "risk": None,
            "intent": None,
            "execution": None,
            "outcome": "failed",
            "reason": "",
            "result": {"status": "none", "r_multiple": None},
            "demo_gate_overridden": bool(
                getattr(self.guard_info, "demo_gate_overridden", False)
            ),
            "demo_gate": {
                "passed": bool(getattr(self.guard_info, "gate_passed", True)),
                "signals": int(getattr(self.guard_info, "signals", 0)),
                "coverage_weeks": round(
                    float(getattr(self.guard_info, "coverage_weeks", 0.0)), 4
                ),
            },
        }

        # 0. close paper trades that hit their stop or their target ---------
        self._resolve_outcomes()

        # 1. strategies ------------------------------------------------------
        prompt_profile = self.config.instruments.get(general.symbol)
        try:
            bundle = generate_strategies(
                self.clients,
                symbol=general.symbol,
                timeframe=general.timeframe,
                context=general.context,
                prompt_kwargs={
                    "mode": self.config.execution.mode,
                    "data_asof": _now(self.config).isoformat(),
                    "atr": prompt_profile.atr if prompt_profile else None,
                    "instrument_meta_ref": (
                        prompt_profile.symbol if prompt_profile else general.symbol
                    ),
                },
            )
        except StrategyParseError as exc:
            record["outcome"] = "failed"
            record["reason"] = f"strategy_parse_error: {exc}"
            record["strategies"] = {
                getattr(exc, "model", "unknown"): {
                    "model": getattr(exc, "model", "unknown"),
                    "ok": False,
                    "strategy": None,
                    "error": str(exc),
                    "raw": getattr(exc, "raw", None),
                }
            }
            self._emit(record)
            return RoundResult(outcome="failed", record=record)

        record["strategies"] = bundle.to_log_dict()

        first_name, first, second_name, second = self._two_signals(bundle)
        if first is None or second is None:
            record["outcome"] = "failed"
            record["reason"] = "need exactly two model strategies for cross validation"
            self._emit(record)
            return RoundResult(outcome="failed", record=record)

        # 2. instrument resolution (engine side table) ------------------------
        for model_name, signal in ((first_name, first), (second_name, second)):
            if signal.instrument_meta_ref not in self.config.instruments:
                record["outcome"] = "rejected"
                record["reason"] = (
                    f"unknown_instrument_meta_ref: {model_name} referenced "
                    f"{signal.instrument_meta_ref!r}, which is not in the engine side "
                    "instrument table"
                )
                self._emit(record)
                return RoundResult(outcome="rejected", record=record)

        profile = self.config.instruments[first.instrument_meta_ref]
        record["instrument"] = profile.symbol

        # 2b. engine guards on symbol and mode ---------------------------------
        engine_mode = self.config.execution.mode
        for model_name, signal in ((first_name, first), (second_name, second)):
            if signal.symbol != general.symbol:
                record["outcome"] = "rejected"
                record["reason"] = (
                    f"symbol_mismatch: {model_name} proposed {signal.symbol}, "
                    f"engine trades {general.symbol}"
                )
                self._emit(record)
                return RoundResult(outcome="rejected", record=record)
            if signal.mode == "demo" and engine_mode == "dryrun":
                record["outcome"] = "rejected"
                record["reason"] = (
                    f"mode_mismatch: {model_name} requested mode=demo while the engine "
                    "runs in dryrun"
                )
                self._emit(record)
                return RoundResult(outcome="rejected", record=record)

        # 3. cross validation --------------------------------------------------
        try:
            entry_price = self.price_provider.get_price(profile.symbol, first.direction)
        except ExecutionError as exc:
            record["outcome"] = "failed"
            record["reason"] = f"price_error: {exc}"
            self._emit(record)
            return RoundResult(outcome="failed", record=record)

        verdict: CrossVerdict = cross_validate(
            first,
            second,
            entry_price=entry_price,
            atr=profile.atr,
            min_confidence=self.config.risk.min_confidence,
            cross=self.config.cross,
            bar_minutes=general.bar_minutes,
            now=_now(self.config),
        )

        if self.config.cross.adversarial_review and self.config.cross.reviewer:
            reviewer = self.clients.get(self.config.cross.reviewer)
            if reviewer is not None:
                if self.config.cross.reviewer == first_name:
                    subject, other = first, second
                else:
                    subject, other = second, first
                review = adversarial_review(
                    reviewer,
                    subject_model=subject.signal_id,
                    subject=subject,
                    other_rationale=other.rationale,
                )
                verdict = apply_review(verdict, review)

        record["cross"] = verdict.to_log_dict()

        if not verdict.agreed:
            record["outcome"] = "skipped"
            record["reason"] = "; ".join(verdict.reasons)
            self._emit(record)
            return RoundResult(outcome="skipped", record=record)

        # 4. idempotency --------------------------------------------------------
        signal_id = self._signal_key(first, second)
        if self.portfolio.already_executed(signal_id):
            record["outcome"] = "skipped"
            record["reason"] = f"duplicate_signal: {signal_id} was already executed"
            self._emit(record)
            return RoundResult(outcome="skipped", record=record)

        # 5. risk engine -------------------------------------------------------
        state: AccountState = self.account_provider.get_state(self.portfolio)

        # The monthly drawdown breaker trips before the risk engine runs.
        if (
            self.config.breaker.enabled
            and state.monthly_drawdown_pct >= self.config.risk.max_monthly_drawdown_pct
        ):
            self.breaker.trip(
                f"monthly drawdown {state.monthly_drawdown_pct:.4f}% reached the limit "
                f"{self.config.risk.max_monthly_drawdown_pct:.4f}%"
            )
            record["outcome"] = "skipped"
            record["reason"] = (
                f"breaker_tripped: monthly drawdown {state.monthly_drawdown_pct:.4f}% >= "
                f"{self.config.risk.max_monthly_drawdown_pct:.4f}% - a human must clear "
                f"{self.breaker.path}"
            )
            record["account"] = state.to_log_dict()
            self._emit(record)
            return RoundResult(outcome="skipped", record=record)
        decision: RiskDecision = evaluate(
            first,
            RiskContext(
                equity=state.equity,
                open_positions=state.open_positions,
                open_risk_pct=state.open_risk_pct,
                open_correlation_groups=list(state.open_correlation_groups),
                daily_loss_pct=state.daily_loss_pct,
                weekly_loss_pct=state.weekly_loss_pct,
                monthly_drawdown_pct=state.monthly_drawdown_pct,
                trades_this_round=0,
            ),
            self.config.risk,
        )
        record["risk"] = decision.to_log_dict()
        record["account"] = state.to_log_dict()

        if not decision.allowed:
            record["outcome"] = "skipped"
            record["reason"] = f"risk_rejected: {decision.reason}"
            self._emit(record)
            return RoundResult(outcome="skipped", record=record)

        # 6. sizing (engine only) ------------------------------------------------
        try:
            volume = compute_volume(
                risk_amount=decision.risk_amount,
                stop_distance=verdict.sl_distance,
                profile=profile,
            )
        except ExecutionError as exc:
            record["outcome"] = "rejected"
            record["reason"] = f"sizing_error: {exc}"
            self._emit(record)
            return RoundResult(outcome="rejected", record=record)

        intent = OrderIntent(
            signal_id=signal_id,
            symbol=profile.symbol,
            direction=first.direction,
            volume=volume,
            price=entry_price,
            stop_loss=verdict.sl_price,
            take_profit=verdict.tp_price,
            risk_pct=decision.risk_pct,
            risk_amount=decision.risk_amount,
            stop_distance=verdict.sl_distance,
            atr=profile.atr,
            correlation_group=first.correlation_group,
            comment=self.config.execution.comment,
            magic=self.config.execution.magic,
            meta={
                "model_signal_ids": [first.signal_id, second.signal_id],
                "models": [first_name, second_name],
                "sl_atr_mults": [first.sl_atr_mult, second.sl_atr_mult],
                "tp_atr_mults": [first.tp_atr_mult, second.tp_atr_mult],
                "valid_until": [first.valid_until, second.valid_until],
                "time_stop_bars": [first.time_stop_bars, second.time_stop_bars],
                "prohibited_windows": [first.prohibited_windows, second.prohibited_windows],
                "invalidation_conditions": [
                    first.invalidation_condition,
                    second.invalidation_condition,
                ],
                "confidences": [first.confidence, second.confidence],
            },
        )
        record["intent"] = intent.to_log_dict()

        # 7. execution ------------------------------------------------------------
        try:
            execution: ExecutionResult = self.adapter.execute(intent)
        except Exception as exc:  # noqa: BLE001 - the round must never crash the loop
            record["outcome"] = "failed"
            record["reason"] = f"execution_error: {exc}"
            self._emit(record)
            return RoundResult(outcome="failed", record=record)

        record["execution"] = execution.to_log_dict()
        if execution.ok:
            self.portfolio.register(intent)
            record["outcome"] = "executed"
            record["reason"] = "executed"
            record["result"] = {"status": "pending", "r_multiple": None}
        else:
            record["outcome"] = "failed"
            record["reason"] = f"execution_failed: {execution.detail}"

        self._emit(record)
        return RoundResult(outcome=record["outcome"], record=record)

    # ---------------------------------------------------------------- helpers
    def _two_signals(self, bundle: StrategyBundle) -> tuple:
        pairs = [
            (name, result.strategy)
            for name, result in bundle.results.items()
            if result.strategy is not None
        ]
        if len(pairs) < 2:
            return None, None, None, None
        (first_name, first), (second_name, second) = pairs[0], pairs[1]
        return first_name, first, second_name, second

    @staticmethod
    def _signal_key(first: Strategy, second: Strategy) -> str:
        raw = f"{first.signal_id}|{second.signal_id}|{first.symbol}|{first.timeframe}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _emit(self, record: Dict[str, Any]) -> None:
        if self.logger is not None:
            self.logger(record)

    def _resolve_outcomes(self) -> None:
        """Ask the adapter to close paper trades and log the closures."""
        try:
            price = self.price_provider.get_price(
                self.config.general.symbol, "long"
            )
        except Exception:
            return
        for closure in self.adapter.resolve_outcomes(price):
            closure = dict(closure)
            closure.setdefault("ts", datetime.now(timezone.utc).isoformat())
            self._emit(closure)

"""Ask each configured model for one structured strategy."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .errors import StrategyParseError
from .llm.base import LLMClient
from .prompts import STRATEGY_SYSTEM_PROMPT, build_strategy_prompt
from .schema import Strategy, parse_strategy


@dataclass
class StrategyResult:
    """Outcome of asking one model for a strategy."""

    model: str
    strategy: Optional[Strategy] = None
    raw: Optional[str] = None
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.strategy is not None

    def to_log_dict(self) -> dict:
        return {
            "model": self.model,
            "ok": self.ok,
            "strategy": self.strategy.to_log_dict() if self.strategy else None,
            "error": self.error,
        }


@dataclass
class StrategyBundle:
    """All strategies produced for one round."""

    results: Dict[str, StrategyResult] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(result.ok for result in self.results.values())

    def get(self, model: str) -> StrategyResult:
        return self.results[model]

    def strategies(self) -> Dict[str, Strategy]:
        return {name: res.strategy for name, res in self.results.items() if res.strategy}

    def to_log_dict(self) -> dict:
        return {name: result.to_log_dict() for name, result in self.results.items()}


def generate_strategies(
    clients: Dict[str, LLMClient],
    *,
    symbol: str,
    timeframe: str,
    context: str = "",
    system_prompt: str = STRATEGY_SYSTEM_PROMPT,
    prompt_kwargs: Optional[dict] = None,
) -> StrategyBundle:
    """Query every client and parse the answers into :class:`Strategy` objects.

    Args:
        clients: mapping of model name to client.
        symbol: instrument the strategy must describe.
        timeframe: chart timeframe.
        context: optional free-form market context for the prompt.
        system_prompt: overridable for tests.
        prompt_kwargs: extra facts (mode, data_asof, atr, ...) for the prompt.

    Returns:
        StrategyBundle: one :class:`StrategyResult` per model.

    Raises:
        StrategyParseError: when a model answers with something that is not a
            valid strategy. The error is never swallowed - the caller decides
            whether to abort the round.
    """
    if not clients:
        raise StrategyParseError("no model configured for strategy generation")

    prompt_args = {
        "symbol": symbol,
        "timeframe": timeframe,
        "context": context,
    }
    prompt_args.update(prompt_kwargs or {})
    user_prompt = build_strategy_prompt(**prompt_args)

    results: Dict[str, StrategyResult] = {}
    for name, client in clients.items():
        raw = client.complete(system=system_prompt, user=user_prompt)
        try:
            strategy = parse_strategy(raw, model=name)
        except StrategyParseError as exc:
            results[name] = StrategyResult(model=name, raw=raw, error=str(exc))
            raise StrategyParseError(
                f"model {name!r} returned an invalid strategy: {exc}", model=name, raw=raw
            ) from exc
        results[name] = StrategyResult(model=name, strategy=strategy, raw=raw)

    return StrategyBundle(results=results)


def model_names(clients: Dict[str, LLMClient]) -> List[str]:
    return list(clients.keys())

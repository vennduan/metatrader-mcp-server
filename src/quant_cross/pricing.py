"""Price providers.

The entry price is engine side data - a model never states a price. In
dry-run the price comes from the config file, in demo mode from the terminal.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from .config import AppConfig
from .errors import ExecutionError


class PriceProvider:
    """Base class for price providers."""

    def get_price(self, symbol: str, direction: str) -> float:
        raise NotImplementedError


class FixedPriceProvider(PriceProvider):
    """Static prices from the config file (dry-run)."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def get_price(self, symbol: str, direction: str) -> float:
        prices: Dict[str, float] = {}
        for name, profile in self.config.instruments.items():
            if profile.entry_price is not None:
                prices[name] = profile.entry_price

        if symbol in prices:
            return float(prices[symbol])
        raise ExecutionError(
            f"no entry price configured for {symbol}; set "
            f"[instruments.{symbol}] entry_price in the config file"
        )


class ReplayPriceProvider(PriceProvider):
    """Replay a configured price series - one step per round.

    Used by the dry-run to close paper trades without any market connection.
    """

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.index = 0

    def get_price(self, symbol: str, direction: str) -> float:
        series = self.config.pricing.price_series.get(symbol)
        if not series:
            raise ExecutionError(f"no price series configured for {symbol}")
        return float(series[self.index % len(series)])

    def advance(self) -> None:
        """Move to the next price of the series (called once per round)."""
        self.index += 1


class MT5PriceProvider(PriceProvider):
    """Live prices read from the MetaTrader 5 terminal."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def get_price(self, symbol: str, direction: str) -> float:
        prices = self.client.market.get_symbol_price(symbol)
        if not isinstance(prices, dict):
            raise ExecutionError(f"unexpected price payload for {symbol}: {prices!r}")
        key = "ask" if direction == "long" else "bid"
        price = prices.get(key)
        if price is None:
            raise ExecutionError(f"price payload for {symbol} has no {key!r}")
        return float(price)

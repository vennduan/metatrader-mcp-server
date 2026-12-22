"""Exception hierarchy for the quant_cross package.

All errors are explicit: nothing in this package silently swallows a failure.
"""

from __future__ import annotations


class QuantCrossError(Exception):
    """Base class for every error raised by quant_cross."""


class ConfigError(QuantCrossError):
    """Raised when the TOML configuration is missing, malformed or invalid."""


class StrategyParseError(QuantCrossError):
    """Raised when a model response cannot be parsed into a valid Strategy.

    The raw model output is kept on the exception so callers can log exactly
    what the model said instead of a generic "bad json" message.
    """

    def __init__(self, message: str, *, model: str = "", raw: str = "") -> None:
        super().__init__(message)
        self.model = model
        self.raw = raw


class LLMError(QuantCrossError):
    """Raised when an LLM request fails (transport, auth, malformed answer)."""


class LLMConfigurationError(LLMError):
    """Raised when an LLM client is configured with missing/invalid settings."""


class RiskError(QuantCrossError):
    """Raised when the risk engine cannot evaluate a strategy."""


class ExecutionError(QuantCrossError):
    """Raised when an execution adapter fails to run."""


class ExecutionGuardError(ExecutionError):
    """Raised when a hard safety guard refuses to let the adapter start.

    This is the error raised when the MT5 adapter is pointed at a non-demo
    account, or when ``live`` is enabled without the explicit
    ``i_understand_live_risk`` acknowledgement in the configuration file.
    """

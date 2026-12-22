"""quant_cross - dual model cross validation trading pipeline.

Phase 1: two language models produce a structured signal for the same
instrument and timeframe, the signals are cross validated, checked against a
config driven risk engine and only then handed to an execution adapter
(``dryrun`` or ``mt5``).
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]

"""LLM client abstraction.

Two implementations ship with the package:

* :class:`~quant_cross.llm.openai_compat.OpenAICompatibleClient` - talks to any
  OpenAI compatible chat-completions endpoint (OpenAI, DeepSeek, ...).
* :class:`~quant_cross.llm.mock.MockLLMClient` - replays canned answers so the
  pipeline can be exercised offline.
"""

from __future__ import annotations

from typing import List, Protocol, runtime_checkable

from ..errors import LLMError


@runtime_checkable
class LLMClient(Protocol):
    """Minimal contract every strategy model must satisfy."""

    name: str

    def complete(self, *, system: str, user: str) -> str:
        """Return the raw model answer for the given system/user prompt."""
        ...


class BaseLLMClient:
    """Common bookkeeping shared by the concrete clients."""

    def __init__(self, *, name: str) -> None:
        self.name = name
        self.calls: List[dict] = []

    def _record(self, *, system: str, user: str, raw: str) -> None:
        self.calls.append({"system": system, "user": user, "raw": raw})

    def complete(self, *, system: str, user: str) -> str:  # pragma: no cover - abstract
        raise LLMError(f"{type(self).__name__} does not implement complete()")

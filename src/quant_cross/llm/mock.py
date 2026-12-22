"""Offline mock LLM client used for tests and for the phase-1 demo run."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Sequence

from ..errors import LLMConfigurationError
from .base import BaseLLMClient


class MockLLMClient(BaseLLMClient):
    """Replay canned answers, cycling through them when several are given.

    The mock never performs any network call, so the whole pipeline can be
    exercised offline and in unit tests.
    """

    def __init__(self, *, name: str, responses: Sequence[str] | str) -> None:
        super().__init__(name=name)
        if isinstance(responses, str):
            responses = [responses]
        self.responses: List[str] = list(responses)
        if not self.responses:
            raise LLMConfigurationError(f"llm {name!r}: mock needs at least one response")
        self._index = 0

    @classmethod
    def from_file(cls, *, name: str, path: str | Path) -> "MockLLMClient":
        """Load the canned answer from a file (handy for long JSON payloads)."""
        file_path = Path(path)
        if not file_path.exists():
            raise LLMConfigurationError(f"llm {name!r}: mock response file not found: {file_path}")
        return cls(name=name, responses=[file_path.read_text(encoding="utf-8")])

    def complete(self, *, system: str, user: str) -> str:
        raw = self.responses[self._index % len(self.responses)]
        self._index += 1
        self._record(system=system, user=user, raw=raw)
        return raw

    def reset(self) -> None:
        self._index = 0

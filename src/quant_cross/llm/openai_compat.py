"""OpenAI compatible chat-completions client (OpenAI, DeepSeek, gateways...)."""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, Optional

import httpx

from ..errors import LLMConfigurationError, LLMError
from .base import BaseLLMClient

Transport = Optional[Callable[[], Any]]


class OpenAICompatibleClient(BaseLLMClient):
    """Call an OpenAI compatible ``/chat/completions`` endpoint.

    The API key is read from an environment variable named by the caller; it
    is never written to disk or to the logs.
    """

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        model: str,
        api_key: Optional[str] = None,
        api_key_env: str = "",
        temperature: float = 0.0,
        timeout: float = 60.0,
        transport: Transport = None,
    ) -> None:
        super().__init__(name=name)
        if not base_url:
            raise LLMConfigurationError(f"llm {name!r}: base_url is required")
        if not model:
            raise LLMConfigurationError(f"llm {name!r}: model is required")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.timeout = timeout
        self.api_key_env = api_key_env
        self._api_key = api_key
        self._transport = transport

    # ------------------------------------------------------------------ keys
    @property
    def api_key(self) -> str:
        if self._api_key:
            return self._api_key
        if self.api_key_env:
            value = os.environ.get(self.api_key_env, "")
            if value:
                return value
        raise LLMConfigurationError(
            f"llm {self.name!r}: missing API key (set the environment variable "
            f"{self.api_key_env or '<api_key_env>'})"
        )

    # --------------------------------------------------------------- request
    def _payload(self, *, system: str, user: str) -> Dict[str, Any]:
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.temperature,
            "response_format": {"type": "json_object"},
        }

    def complete(self, *, system: str, user: str) -> str:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self.base_url}/chat/completions"
        payload = self._payload(system=system, user=user)

        try:
            if self._transport is not None:
                response = self._transport().post(
                    url, json=payload, headers=headers, timeout=self.timeout
                )
            else:
                response = httpx.post(
                    url, json=payload, headers=headers, timeout=self.timeout
                )
        except httpx.HTTPError as exc:
            raise LLMError(f"llm {self.name!r}: request failed: {exc}") from exc

        if response.status_code >= 400:
            raise LLMError(
                f"llm {self.name!r}: HTTP {response.status_code}: {response.text[:400]}"
            )

        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except Exception as exc:
            raise LLMError(f"llm {self.name!r}: unexpected response payload: {exc}") from exc

        if not isinstance(content, str) or not content.strip():
            raise LLMError(f"llm {self.name!r}: empty completion")

        self._record(system=system, user=user, raw=content)
        return content

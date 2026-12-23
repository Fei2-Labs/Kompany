"""Deterministic fake provider for tests and offline runs."""

from __future__ import annotations

from typing import Any

from .types import ProviderRequest, ProviderResponse, Usage


def _words(text: str) -> int:
    return len(text.split())


class EchoProvider:
    """Replies ``Echo: <last user message>`` with word-count usage; never touches the
    network, a CLI or an SDK.

    Records every request in ``calls``. Supports the tool-use path too (it requests no
    tools and ends the turn), so a host's agentic loop can run against it.
    """

    name = "echo"
    supports_native_tools = True

    def __init__(self, *, prefix: str = "Echo: ") -> None:
        self.prefix = prefix
        self.calls: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.calls.append(request)
        return self._reply(request, request.prompt)

    def complete_with_tools(self, request: ProviderRequest) -> ProviderResponse:
        self.calls.append(request)
        last_user = next((m for m in reversed(request.messages) if m.get("role") == "user"), None)
        content: Any = (last_user or {}).get("content", "")
        return self._reply(request, content if isinstance(content, str) else str(content), tools=True)

    def _reply(self, request: ProviderRequest, said: str, *, tools: bool = False) -> ProviderResponse:
        text = f"{self.prefix}{said}"
        return ProviderResponse(
            text=text,
            usage=Usage(_words(request.system) + _words(said), _words(text)),
            model=request.model,
            stop_reason="end_turn" if tools else None,
            raw_assistant_message={"role": "assistant", "content": text} if tools else None,
        )

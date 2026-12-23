"""Stdlib-typed request / response / usage records and the provider protocol.

These are the whole contract between a host's LLM client and a provider
transport: the host builds a :class:`ProviderRequest`, a provider returns a
:class:`ProviderResponse`, and the response's :class:`Usage` is what the host
prices (``fei2_agent_core.llm.models.estimate_cost``) and books through its own
ledger. A provider never books cost itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence, runtime_checkable


@dataclass
class ToolSpec:
    """Provider-neutral tool definition.

    ``parameters`` is a JSON-schema object describing the tool's arguments; each
    provider translates the spec to its own wire format.
    """

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=lambda: {
        "type": "object", "properties": {}
    })

    def to_anthropic(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters or {"type": "object", "properties": {}},
        }

    def to_openai(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters or {"type": "object", "properties": {}},
            },
        }


@dataclass
class ToolCallRequest:
    """One tool invocation the model asked for, provider-normalized.

    ``call_id`` is the provider's correlation id (Anthropic ``tool_use`` block id /
    OpenAI ``tool_call`` id) that the matching result must echo back.
    """

    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Usage:
    """Tokens a call consumed, as the provider reported them (CLI providers that report
    nothing yield zeros)."""

    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderRequest:
    """One provider call.

    Text completion uses ``prompt``; native tool use (``complete_with_tools``) uses
    ``messages`` (a provider-native multi-turn list), ``tools`` and ``tool_choice``.
    ``timeout_seconds`` bounds CLI-backed providers (``None`` = the provider's
    default); API providers use their SDK's own timeouts.
    """

    model: str
    system: str = ""
    prompt: str = ""
    max_tokens: int = 4096
    messages: Sequence[dict[str, Any]] = ()
    tools: Sequence[ToolSpec] = ()
    tool_choice: str = "auto"
    timeout_seconds: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderResponse:
    """What a provider returned: text, tool calls and usage.

    ``raw_assistant_message`` is the provider-native assistant turn, to be replayed
    verbatim on the next tool-use turn so tool-result ids line up.
    """

    text: str
    usage: Usage
    model: str
    tool_calls: tuple[ToolCallRequest, ...] = ()
    stop_reason: str | None = None
    raw_assistant_message: Any = None


@runtime_checkable
class LLMProvider(Protocol):
    """A transport that sends one request and returns text, tool calls and usage.

    ``complete_with_tools`` raises ``ValueError`` when ``supports_native_tools`` is
    false (the CLI vehicles). Failures surface as the SDK's own exceptions (API
    providers) or ``RuntimeError`` with an actionable message (CLI providers).
    """

    name: str
    supports_native_tools: bool

    def complete(self, request: ProviderRequest) -> ProviderResponse: ...

    def complete_with_tools(self, request: ProviderRequest) -> ProviderResponse: ...

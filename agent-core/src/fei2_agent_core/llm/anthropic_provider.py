"""Anthropic Messages API provider (needs the ``anthropic`` extra)."""

from __future__ import annotations

from typing import Any

from ._sdk import import_anthropic
from .types import ProviderRequest, ProviderResponse, ToolCallRequest, Usage


def make_anthropic_client(api_key: str | None = None) -> Any:
    """Build an ``anthropic.Anthropic`` client, importing the SDK lazily."""
    return import_anthropic().Anthropic(api_key=api_key)


def anthropic_block_to_dict(block: Any) -> dict[str, Any]:
    """Convert an Anthropic content block (SDK object) to a plain dict.

    Used to replay the assistant turn back into the next request without
    depending on the SDK's serialization. Falls back to ``model_dump``
    when available.
    """
    btype = getattr(block, "type", None)
    if btype == "text":
        return {"type": "text", "text": getattr(block, "text", "") or ""}
    if btype == "tool_use":
        return {
            "type": "tool_use",
            "id": block.id,
            "name": block.name,
            "input": dict(block.input or {}),
        }
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        return dump()
    return {"type": btype}


class AnthropicProvider:
    """Anthropic Messages API, with native ``tool_use``.

    Pass ``client`` to reuse an existing SDK client (the host owns its lifetime);
    otherwise one is built lazily from ``api_key`` on first use.
    """

    name = "anthropic"
    supports_native_tools = True

    def __init__(self, api_key: str | None = None, *, client: Any = None) -> None:
        self._api_key = api_key
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = make_anthropic_client(self._api_key)
        return self._client

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        response = self.client.messages.create(
            model=request.model,
            max_tokens=request.max_tokens,
            system=request.system,
            messages=[{"role": "user", "content": request.prompt}],
        )
        return ProviderResponse(
            text=response.content[0].text,
            usage=Usage(response.usage.input_tokens, response.usage.output_tokens),
            model=request.model,
        )

    def complete_with_tools(self, request: ProviderRequest) -> ProviderResponse:
        """Messages API with ``tools=`` + ``tool_use`` blocks.

        ``request.messages`` is a provider-native multi-turn list (user /
        assistant / tool_result content blocks). The caller threads the prior
        assistant message + ``tool_result`` user message between turns; this only
        translates tools and reads ``tool_use`` blocks out.
        """
        kwargs: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": request.system,
            "messages": request.messages,
            "tools": [t.to_anthropic() for t in request.tools],
        }
        if request.tool_choice in ("required", "any"):
            kwargs["tool_choice"] = {"type": "any"}
        elif request.tool_choice == "auto":
            kwargs["tool_choice"] = {"type": "auto"}
        response = self.client.messages.create(**kwargs)

        text_parts: list[str] = []
        tool_calls: list[ToolCallRequest] = []
        for block in response.content:
            btype = getattr(block, "type", None)
            if btype == "text":
                text_parts.append(getattr(block, "text", "") or "")
            elif btype == "tool_use":
                tool_calls.append(
                    ToolCallRequest(
                        call_id=block.id,
                        name=block.name,
                        arguments=dict(block.input or {}),
                    )
                )
        # Serialize the assistant turn so the caller can replay it verbatim
        # before appending the tool_result user message (Anthropic requires
        # the assistant tool_use turn to precede its tool_result).
        assistant_msg = {
            "role": "assistant",
            "content": [anthropic_block_to_dict(b) for b in response.content],
        }
        return ProviderResponse(
            text="".join(text_parts),
            usage=Usage(response.usage.input_tokens, response.usage.output_tokens),
            model=request.model,
            tool_calls=tuple(tool_calls),
            stop_reason=response.stop_reason,
            raw_assistant_message=assistant_msg,
        )

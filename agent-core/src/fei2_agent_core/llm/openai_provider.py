"""OpenAI and OpenAI-compatible chat-completions providers (need the ``openai`` extra).

Covers OpenAI itself, Gemini / GLM / Kimi through their OpenAI-compatible endpoints,
any custom OpenAI-compatible proxy, and the ChatGPT-subscription (Codex backend)
route, which differs only in its client: a bearer-token client plus attribution
headers. The core never reads or stores the token — the host passes it in.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from ._sdk import import_openai
from .providers import PROVIDER_BASE_URLS, Provider
from .types import ProviderRequest, ProviderResponse, ToolCallRequest, Usage

# Hidden attribution headers the native Codex route expects (research §2:
# "originator, version, User-Agent attached only on that native Codex
# route"). TODO(verify-live): exact header names/values are from OpenClaw
# docs, NOT confirmed against OpenAI; a host may override originator/version.
CHATGPT_OAUTH_DEFAULT_HEADERS: dict[str, str] = {
    "originator": "codex_cli_rs",
    "User-Agent": "kompany-codex-oauth",
}

CHATGPT_OAUTH_MODEL_PREFIX = "chatgpt-oauth:"


def make_openai_client(
    api_key: str | None,
    base_url: str | None = None,
    *,
    default_headers: Mapping[str, str] | None = None,
) -> Any:
    """Build an ``openai.OpenAI`` client, importing the SDK lazily.

    ``base_url``/``default_headers`` are passed only when set, so the SDK's own
    defaults (api.openai.com) apply otherwise.
    """
    openai = import_openai()
    kwargs: dict[str, Any] = {"api_key": api_key}
    if base_url:
        kwargs["base_url"] = base_url
    if default_headers:
        kwargs["default_headers"] = dict(default_headers)
    return openai.OpenAI(**kwargs)


def chatgpt_oauth_client(
    access_token: str,
    *,
    base_url: str | None = None,
    originator: str | None = None,
    version: str | None = None,
) -> Any:
    """OpenAI-compatible client bound to a ChatGPT/Codex OAuth bearer token.

    Targets the native Codex route (not api.openai.com) with its attribution
    headers. Build a fresh client per access token: the token rotates on refresh and
    caching would pin a stale one.
    """
    headers = dict(CHATGPT_OAUTH_DEFAULT_HEADERS)
    if originator:
        headers["originator"] = originator
    if version:
        headers["version"] = version
    return make_openai_client(
        access_token,
        base_url or PROVIDER_BASE_URLS.get(Provider.CHATGPT_OAUTH),
        default_headers=headers,
    )


def oauth_model_name(model: str) -> str:
    """Strip the ``chatgpt-oauth:`` routing prefix to the bare model id.

    The prefix is a host routing marker; the backend wants the plain model name
    (e.g. ``gpt-5``).
    """
    if model.lower().startswith(CHATGPT_OAUTH_MODEL_PREFIX):
        return model.split(":", 1)[1] or model
    return model


class OpenAICompatibleProvider:
    """``chat.completions`` against any OpenAI-compatible endpoint.

    ``request.model`` is sent as-is (the wire model id); a host that routes with
    prefixes strips them first (:func:`oauth_model_name`). Pass ``client`` to reuse
    an existing SDK client; otherwise one is built lazily from ``api_key`` /
    ``base_url`` on first use.
    """

    supports_native_tools = True

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        *,
        client: Any = None,
        name: str = "openai",
    ) -> None:
        self.name = name
        self._api_key = api_key
        self._base_url = base_url
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = make_openai_client(self._api_key, self._base_url)
        return self._client

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        response = self.client.chat.completions.create(
            model=request.model,
            max_tokens=request.max_tokens,
            messages=[
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.prompt},
            ],
        )
        choice = response.choices[0].message
        usage = response.usage
        return ProviderResponse(
            text=choice.content or "",
            usage=Usage(
                usage.prompt_tokens if usage else 0,
                usage.completion_tokens if usage else 0,
            ),
            model=request.model,
        )

    def complete_with_tools(self, request: ProviderRequest) -> ProviderResponse:
        """``chat.completions`` with ``tools=`` / ``tool_calls``.

        ``request.messages`` already includes the system message at index 0 when the
        caller built the list; to keep the caller provider-neutral ``request.system``
        is prepended here if it isn't already present.
        """
        messages = list(request.messages)
        full_messages: list[dict[str, Any]] = []
        if not (messages and messages[0].get("role") == "system"):
            full_messages.append({"role": "system", "content": request.system})
        full_messages.extend(messages)

        response = self.client.chat.completions.create(
            model=request.model,
            max_tokens=request.max_tokens,
            messages=full_messages,
            tools=[t.to_openai() for t in request.tools],
            tool_choice=request.tool_choice,
        )
        choice = response.choices[0].message
        usage = response.usage
        tool_calls: list[ToolCallRequest] = []
        for tc in getattr(choice, "tool_calls", None) or []:
            raw_args = getattr(tc.function, "arguments", "") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (ValueError, TypeError):
                args = {}
            tool_calls.append(
                ToolCallRequest(call_id=tc.id, name=tc.function.name, arguments=args)
            )
        # Replay the assistant message verbatim on the next turn so the
        # tool_call ids line up with the role:"tool" results.
        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": choice.content or "",
        }
        if tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "id": tc.call_id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments),
                    },
                }
                for tc in tool_calls
            ]
        return ProviderResponse(
            text=choice.content or "",
            usage=Usage(
                usage.prompt_tokens if usage else 0,
                usage.completion_tokens if usage else 0,
            ),
            model=request.model,
            tool_calls=tuple(tool_calls),
            stop_reason=getattr(response.choices[0], "finish_reason", None),
            raw_assistant_message=assistant_msg,
        )

"""Provider dispatch mixin for LLMClient.

The provider transports live in ``fei2_agent_core.llm`` (ADR-0012): this mixin keeps
what is Kompany's — settings / OAuth-store lookups, client caching on the
``LLMClient``, provider routing, and conversion of the core's
:class:`~fei2_agent_core.llm.ProviderResponse` into :class:`LLMResponse`. The ``_call_*``
method names and signatures are unchanged (tests and plugins call or replace them).
"""

from __future__ import annotations

import logging
from typing import Any

from fei2_agent_core.llm import (
    NATIVE_TOOL_PROVIDERS as _NATIVE_TOOL_PROVIDERS,
    AnthropicProvider,
    ClaudeCodeProvider,
    CodexCliProvider,
    OpencodeCliProvider,
    OpenAICompatibleProvider,
    ProviderRequest,
    ProviderResponse,
    anthropic_block_to_dict as _anthropic_block_to_dict,
    chatgpt_oauth_client,
    is_quota_error,
    make_anthropic_client,
    make_openai_client,
    oauth_model_name,
    provider_supports_native_tools,
)
from fei2_agent_core.llm.openai_provider import (
    CHATGPT_OAUTH_DEFAULT_HEADERS as _CHATGPT_OAUTH_DEFAULT_HEADERS,
)

from kompany.llm.claude_code import (
    DEFAULT_TIMEOUT_SECONDS as CLAUDE_CODE_DEFAULT_TIMEOUT,
    SILENT_TIMEOUT_HINT as CLAUDE_CODE_SILENT_TIMEOUT_HINT,
)
from kompany.llm.cli_providers import (
    DEFAULT_TIMEOUT_SECONDS as CLI_DEFAULT_TIMEOUT,
)
from kompany.llm.providers import Provider, PROVIDER_BASE_URLS, detect_provider
from kompany.core.text import clean_text, clean_value
from kompany.llm.client_parts._types import (
    LLMResponse,
    ToolCallRequest,
    ToolSpec,
)

log = logging.getLogger(__name__)

__all__ = [
    "ProviderMixin",
    "provider_supports_native_tools",
    "_NATIVE_TOOL_PROVIDERS",
    "_CHATGPT_OAUTH_DEFAULT_HEADERS",
    "_anthropic_block_to_dict",
]


def _clean_tool_calls(calls: Any) -> list[ToolCallRequest]:
    return [
        ToolCallRequest(
            call_id=clean_text(call.call_id, where="llm.response.tool_call_id"),
            name=clean_text(call.name, where="llm.response.tool_name"),
            arguments=clean_value(call.arguments, where="llm.response.tool_arguments"),
        )
        for call in (calls or [])
    ]


def _clean_tool_specs(tools: Any) -> list[ToolSpec]:
    return [
        ToolSpec(
            name=clean_text(spec.name, where="llm.request.tool_name"),
            description=clean_text(spec.description, where="llm.request.tool_description"),
            parameters=clean_value(spec.parameters, where="llm.request.tool_parameters"),
        )
        for spec in (tools or [])
    ]


def _to_llm_response(resp: ProviderResponse) -> LLMResponse:
    """The core's provider response as Kompany's LLMResponse (cost is booked later)."""
    return LLMResponse(
        text=clean_text(resp.text, where="llm.response.text"),
        input_tokens=resp.usage.input_tokens,
        output_tokens=resp.usage.output_tokens,
        cost_usd=0.0,
        model=resp.model,
        tool_calls=_clean_tool_calls(resp.tool_calls),
        stop_reason=resp.stop_reason,
        raw_assistant_message=clean_value(
            resp.raw_assistant_message, where="llm.response.assistant_message"
        ),
    )


class ProviderMixin:
    """Mixin providing provider dispatch methods for LLMClient.

    Assumes the host class provides:
      - self.settings
      - self.silent_timeout_seconds
      - self._anthropic_client
      - self._openai_clients (dict[Provider, Any])
      - self.provider_error_handler
    """

    def _refuse_unopened_key(self, name: str) -> None:
        """The key is stored but the vault key does not open it: say so instead of "no key"."""
        if name in getattr(self.settings, "_unopened_credentials", ()) and not getattr(self.settings, name, ""):
            from kompany.state.credentials import CredentialDoesNotOpen

            raise CredentialDoesNotOpen(name)

    def _get_anthropic_client(self) -> Any:
        """Lazy-init the Anthropic client."""
        if self._anthropic_client is None:
            self._refuse_unopened_key("anthropic_api_key")
            self._anthropic_client = make_anthropic_client(
                self.settings.anthropic_api_key
            )
        return self._anthropic_client

    def _get_openai_client(self, provider: Provider) -> Any:
        """Lazy-init an OpenAI-compatible client for the given provider."""
        if provider not in self._openai_clients:
            self._refuse_unopened_key(f"{provider.value}_api_key")
            api_key = self.settings.get_api_key_for_provider(provider.value)
            if provider == Provider.CUSTOM:
                base_url = self.settings.custom_base_url
            else:
                base_url = PROVIDER_BASE_URLS.get(provider)

            self._openai_clients[provider] = make_openai_client(api_key, base_url)
        return self._openai_clients[provider]

    def _get_chatgpt_oauth_client(self) -> Any:
        """Build an OpenAI-compatible client bound to the OAuth bearer token.

        Routes through the Codex backend (research §2). The bearer comes
        from the OAuth token store (auto-refreshed on expiry); the base_url
        + attribution headers target the native Codex route, NOT
        api.openai.com.

        The host LLMClient must expose ``self.oauth_token_store`` (an
        :class:`~kompany.llm.oauth.token_store.OAuthTokenStore`). The engine
        wires it; when absent we raise a clear error rather than silently
        falling back to API billing. The token store and the
        ``KOMPANY_CHATGPT_OAUTH_*`` overrides are Kompany's; the core only
        receives the resolved token / base URL / header values.
        """
        import os

        store = getattr(self, "oauth_token_store", None)
        if store is None:
            raise RuntimeError(
                "chatgpt-oauth provider selected but no OAuth token store is "
                "wired — run `kompany auth openai` and ensure the engine "
                "passes oauth_token_store to LLMClient."
            )
        access_token = store.get_access_token()
        if not access_token:
            raise RuntimeError(
                "not logged in to ChatGPT/Codex — run `kompany auth openai`."
            )
        # A fresh client per access token keeps the bearer current after a
        # refresh (the access token rotates; caching would pin a stale one).
        return chatgpt_oauth_client(
            access_token,
            base_url=os.environ.get("KOMPANY_CHATGPT_OAUTH_BASE_URL") or None,
            originator=os.environ.get("KOMPANY_CHATGPT_OAUTH_ORIGINATOR"),
            version=os.environ.get("KOMPANY_CHATGPT_OAUTH_VERSION"),
        )

    def _oauth_model_name(self, model: str) -> str:
        """Strip the ``chatgpt-oauth:`` routing prefix to the bare model id.

        The prefix is a Kompany routing marker; the backend wants the plain
        model name (e.g. ``gpt-5``).
        """
        return oauth_model_name(model)

    def _resolve_provider(self, model: str) -> Provider:
        """Determine which provider to use for a model.

        Resolution order:
          1. CLI-provider model ids (``claude-code:*``, ``codex:*``,
             ``opencode:*``) always route to the corresponding local
             CLI. The prefix is an explicit operator choice ("use my
             subscription CLI, not an API endpoint"), so it wins even
             over a configured custom base_url — a custom
             OpenAI-compatible proxy can't serve a CLI-only id anyway.
          2. If the operator wired a custom OpenAI-compatible endpoint
             (``custom_base_url`` set), route through it regardless of
             the model name AND regardless of whether custom_api_key
             is currently loaded on the in-memory settings. Custom
             endpoints commonly proxy upstream ids (gpt-5.5,
             claude-sonnet-4, gemini-2-flash, ...); the operator's
             intent when they provided a base_url is "send everything
             through THIS endpoint." If the api_key is missing the
             OpenAI SDK will surface a clear 401 against the right
             endpoint — that's a fixable user-side issue, not a reason
             to silently misroute to api.openai.com.
          3. Otherwise, infer from the model name prefix.
          4. Final fallback: Anthropic.
        """
        detected = detect_provider(model)
        if detected in (
            Provider.CLAUDE_CODE,
            Provider.CODEX_CLI,
            Provider.OPENCODE_CLI,
            # OAuth-subscription routing is an explicit "use my ChatGPT sub"
            # choice — it wins over a configured custom_base_url just like
            # the CLI prefixes do.
            Provider.CHATGPT_OAUTH,
        ):
            return detected
        if self.settings.custom_base_url:
            return Provider.CUSTOM
        if detected is not None:
            return detected
        return Provider.ANTHROPIC

    def _is_quota_error(self, error: Exception) -> bool:
        return is_quota_error(error)

    def _handle_provider_error(
        self,
        error: Exception,
        provider: Provider,
        model: str,
        agent_name: str,
        directive_id: str | None,
    ) -> None:
        if not self.provider_error_handler or not self._is_quota_error(error):
            return
        self.provider_error_handler({
            "reason": "quota_exhausted",
            "provider": provider.value,
            "model": model,
            "agent_name": agent_name,
            "directive_id": directive_id,
            "error_type": type(error).__name__,
            "error": str(error),
        })

    def _invoke_provider(
        self,
        provider: Provider,
        model: str,
        system: str,
        prompt: str,
        max_tokens: int,
        *,
        agent_name: str,
        directive_id: str | None,
    ) -> LLMResponse:
        """Dispatch to the right provider and return the raw response.

        The provider-error handler is **not** invoked here — callers
        decide when to call it (only after a real failure, not after a
        soft timeout).
        """
        from kompany.core.restart_needed import refuse_outbound

        # Last guard before a model request: one bad character must not fail a task.
        model = clean_text(model, where="llm.request.model")
        system = clean_text(system, where="llm.request.system")
        prompt = clean_text(prompt, where="llm.request.prompt")
        refuse_outbound('a call to a model provider')
        if provider == Provider.CLAUDE_CODE:
            return self._call_claude_code(model, system, prompt, max_tokens)
        if provider in (Provider.CODEX_CLI, Provider.OPENCODE_CLI):
            return self._call_cli_provider(provider, model, system, prompt)
        if provider == Provider.ANTHROPIC:
            return self._call_anthropic(model, system, prompt, max_tokens)
        return self._call_openai_compatible(
            provider, model, system, prompt, max_tokens
        )

    def _openai_client_for(self, provider: Provider, model: str) -> tuple[Any, str]:
        """Return (client, wire_model) for an OpenAI-compatible provider.

        The OAuth-subscription provider needs a bearer-token client + the
        ``chatgpt-oauth:`` prefix stripped from the model id; every other
        OpenAI-compatible provider uses the standard api-key client and the
        model id unchanged.
        """
        if provider == Provider.CHATGPT_OAUTH:
            return self._get_chatgpt_oauth_client(), self._oauth_model_name(model)
        return self._get_openai_client(provider), model

    def _call_anthropic(
        self, model: str, system: str, prompt: str, max_tokens: int
    ) -> LLMResponse:
        """Call the Anthropic API."""
        provider = AnthropicProvider(client=self._get_anthropic_client())
        return _to_llm_response(provider.complete(ProviderRequest(
            model=model, system=system, prompt=prompt, max_tokens=max_tokens,
        )))

    def _call_claude_code(
        self, model: str, system: str, prompt: str, max_tokens: int
    ) -> LLMResponse:
        """Call the locally installed ``claude`` CLI in headless mode.

        Subprocess mechanics live in :mod:`fei2_agent_core.llm.claude_code`.
        ``max_tokens`` is accepted for signature parity with the other
        providers but not forwarded — the CLI's print mode has no
        max-tokens knob.
        """
        timeout = self.silent_timeout_seconds or CLAUDE_CODE_DEFAULT_TIMEOUT
        provider = ClaudeCodeProvider(
            timeout_seconds=timeout,
            silent_timeout_hint=CLAUDE_CODE_SILENT_TIMEOUT_HINT,
        )
        return _to_llm_response(provider.complete(ProviderRequest(
            model=model, system=system, prompt=prompt, timeout_seconds=timeout,
        )))

    def _call_cli_provider(
        self, provider: Provider, model: str, system: str, prompt: str
    ) -> LLMResponse:
        """Call a locally installed agent CLI (codex / opencode) one-shot.

        Subprocess mechanics live in :mod:`fei2_agent_core.llm.cli_providers`.
        Like ``_call_claude_code`` there's no max-tokens knob — the CLIs
        don't expose one in single-shot mode.
        """
        timeout = self.silent_timeout_seconds or CLI_DEFAULT_TIMEOUT
        cli_provider = (
            CodexCliProvider if provider == Provider.CODEX_CLI else OpencodeCliProvider
        )(timeout_seconds=timeout)
        return _to_llm_response(cli_provider.complete(ProviderRequest(
            model=model, system=system, prompt=prompt, timeout_seconds=timeout,
        )))

    def _call_openai_compatible(
        self,
        provider: Provider,
        model: str,
        system: str,
        prompt: str,
        max_tokens: int,
    ) -> LLMResponse:
        """Call an OpenAI-compatible API (OpenAI, Gemini, GLM, Kimi, custom,
        chatgpt-oauth)."""
        client, model = self._openai_client_for(provider, model)
        transport = OpenAICompatibleProvider(client=client, name=provider.value)
        return _to_llm_response(transport.complete(ProviderRequest(
            model=model, system=system, prompt=prompt, max_tokens=max_tokens,
        )))

    # ------------------------------------------------------------------
    # native tool_use (06-16-agentic-chat-engine P1)
    # ------------------------------------------------------------------

    def supports_native_tools(self, model: str) -> bool:
        """Whether ``model`` resolves to a native-tool-capable provider."""
        return provider_supports_native_tools(self._resolve_provider(model))

    def _invoke_provider_with_tools(
        self,
        provider: Provider,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        max_tokens: int,
        tool_choice: str,
    ) -> LLMResponse:
        """Dispatch a native tool_use call. Per-provider, NOT uniform."""
        from kompany.core.restart_needed import refuse_outbound

        # Last guard before a model request: clean prompts, tool results and tools.
        model = clean_text(model, where="llm.request.model")
        system = clean_text(system, where="llm.request.system")
        messages = clean_value(messages, where="llm.request.messages")
        tools = _clean_tool_specs(tools)
        refuse_outbound('a call to a model provider')
        if provider == Provider.ANTHROPIC:
            return self._call_anthropic_tools(
                model, system, messages, tools, max_tokens, tool_choice
            )
        if provider in _NATIVE_TOOL_PROVIDERS:
            return self._call_openai_compatible_tools(
                provider, model, system, messages, tools, max_tokens, tool_choice
            )
        raise ValueError(
            f"provider {provider.value!r} does not support native tool_use"
        )

    def _call_anthropic_tools(
        self,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        max_tokens: int,
        tool_choice: str,
    ) -> LLMResponse:
        """Anthropic Messages API with ``tools=`` + ``tool_use`` blocks.

        ``messages`` is a provider-native multi-turn list (user /
        assistant / tool_result content blocks). The caller threads the
        prior assistant message + ``tool_result`` user message between
        turns; the core provider translates tools and reads ``tool_use``
        blocks out.
        """
        provider = AnthropicProvider(client=self._get_anthropic_client())
        return _to_llm_response(provider.complete_with_tools(ProviderRequest(
            model=model, system=system, max_tokens=max_tokens,
            messages=messages, tools=tools, tool_choice=tool_choice,
        )))

    def _call_openai_compatible_tools(
        self,
        provider: Provider,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        max_tokens: int,
        tool_choice: str,
    ) -> LLMResponse:
        """OpenAI-compatible chat.completions with ``tools=``/``tool_calls``.

        ``messages`` already includes the system message at index 0 when
        the caller built the list, but to keep the caller provider-neutral
        the core provider prepends ``system`` if it isn't already present.
        """
        client, model = self._openai_client_for(provider, model)
        transport = OpenAICompatibleProvider(client=client, name=provider.value)
        return _to_llm_response(transport.complete_with_tools(ProviderRequest(
            model=model, system=system, max_tokens=max_tokens,
            messages=messages, tools=tools, tool_choice=tool_choice,
        )))

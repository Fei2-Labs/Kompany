"""LLM provider transports: send a request, get text, tool calls and usage back.

Standard library only at import time. The model SDKs are optional extras
(``fei2-agent-core[anthropic]``, ``fei2-agent-core[openai]``), imported lazily inside
the provider that uses them; using such a provider without its extra raises
:class:`MissingExtraError` naming the extra to install. CLI-backed providers
(``claude``, ``codex``, ``opencode``, ``kiro``) need no SDK, only the CLI on PATH.

A provider never books cost: it returns :class:`Usage`, the host prices it
(:func:`estimate_cost`) and records it through its own ledger / ``CostSink``.
Credentials are inputs (``api_key=``, an OAuth access token); the core never reads a
host's credential store.
"""

from ._sdk import MissingExtraError
from .anthropic_provider import AnthropicProvider, anthropic_block_to_dict, make_anthropic_client
from .claude_code import ClaudeCodeProvider
from .cli_providers import CodexCliProvider, OpencodeCliProvider
from .echo import EchoProvider
from .errors import is_quota_error
from .kiro_acp import KiroAcpProvider, KiroSessionError, KiroToolAttempt
from .models import ModelPricing, estimate_cost, resolve_cost
from .openai_provider import (
    OpenAICompatibleProvider,
    chatgpt_oauth_client,
    make_openai_client,
    oauth_model_name,
)
from .providers import (
    NATIVE_TOOL_PROVIDERS,
    PROVIDER_BASE_URLS,
    Provider,
    detect_provider,
    provider_supports_native_tools,
)
from .types import (
    LLMProvider,
    ProviderRequest,
    ProviderResponse,
    ToolCallRequest,
    ToolSpec,
    Usage,
)

__all__ = [
    "NATIVE_TOOL_PROVIDERS",
    "PROVIDER_BASE_URLS",
    "AnthropicProvider",
    "ClaudeCodeProvider",
    "CodexCliProvider",
    "EchoProvider",
    "KiroAcpProvider",
    "KiroSessionError",
    "KiroToolAttempt",
    "LLMProvider",
    "MissingExtraError",
    "ModelPricing",
    "OpenAICompatibleProvider",
    "OpencodeCliProvider",
    "Provider",
    "ProviderRequest",
    "ProviderResponse",
    "ToolCallRequest",
    "ToolSpec",
    "Usage",
    "anthropic_block_to_dict",
    "chatgpt_oauth_client",
    "detect_provider",
    "estimate_cost",
    "is_quota_error",
    "make_anthropic_client",
    "make_openai_client",
    "oauth_model_name",
    "provider_supports_native_tools",
    "resolve_cost",
]

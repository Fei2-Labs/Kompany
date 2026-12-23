"""Lazy access to the optional model SDKs.

The core has no runtime dependencies. The provider SDKs are extras
(``fei2-agent-core[anthropic]``, ``fei2-agent-core[openai]``) and are imported only
inside the provider that uses them, so importing ``fei2_agent_core.llm`` never needs
them. The imports are literal ``import`` statements inside functions (not
``importlib``) so freezers such as PyInstaller still discover them.
"""

from __future__ import annotations

from types import ModuleType


class MissingExtraError(ImportError):
    """A provider was used without the optional SDK it needs."""

    def __init__(self, sdk: str, extra: str) -> None:
        self.sdk = sdk
        self.extra = extra
        super().__init__(
            f"the {sdk!r} package is required for this provider but is not installed "
            f"— pip install 'fei2-agent-core[{extra}]'"
        )


def import_anthropic() -> ModuleType:
    try:
        import anthropic
    except ImportError as exc:
        raise MissingExtraError("anthropic", "anthropic") from exc
    return anthropic


def import_openai() -> ModuleType:
    try:
        import openai
    except ImportError as exc:
        raise MissingExtraError("openai", "openai") from exc
    return openai

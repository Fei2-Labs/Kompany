"""Local ``claude`` CLI provider — headless ``-p`` mode, subscription auth.

The subprocess mechanics moved to ``fei2_agent_core.llm.claude_code`` (ADR-0012); this
module keeps the old import path and the Kompany-specific parts: the
``KOMPANY_CLI_TIMEOUT_SECONDS`` default and the timeout hint that names Kompany's own
knobs. Cost recording stays in :class:`kompany.llm.client.LLMClient`.
"""

from __future__ import annotations

import json  # noqa: F401 — kept: callers/tests reach ``claude_code.json`` / ``.subprocess``
import os
import subprocess  # noqa: F401

from fei2_agent_core.llm.claude_code import run_claude_code as _core_run_claude_code

from kompany.llm.cli_env import cli_child_env  # noqa: F401 — kept for old ``claude_code.cli_child_env`` users

# Completes the core's "no output at all — …" timeout message with Kompany's knobs.
SILENT_TIMEOUT_HINT = (
    "check for stale kompany-mcp/claude processes and raise KOMPANY_CLI_TIMEOUT_SECONDS "
    "only if calls are legitimately slow"
)


def default_timeout_seconds() -> float:
    """Spawn timeout. 120 s by default (#30: a healthy call takes seconds; a
    300 s blind stall hid the real problem). Override with
    ``KOMPANY_CLI_TIMEOUT_SECONDS``."""
    raw = os.environ.get("KOMPANY_CLI_TIMEOUT_SECONDS", "").strip()
    try:
        return float(raw) if raw else 120.0
    except ValueError:
        return 120.0


DEFAULT_TIMEOUT_SECONDS = default_timeout_seconds()


def run_claude_code(
    model: str, system: str, prompt: str, timeout: float
) -> tuple[str, int, int]:
    """Run one headless ``claude -p`` call.

    Returns ``(text, input_tokens, output_tokens)`` parsed from the
    CLI's JSON output. Raises :class:`RuntimeError` with an actionable
    message when the binary is missing, exits non-zero, times out, or
    emits non-JSON output — the existing provider-error handling in
    ``LLMClient`` wraps it.
    """
    return _core_run_claude_code(
        model, system, prompt, timeout, silent_timeout_hint=SILENT_TIMEOUT_HINT
    )

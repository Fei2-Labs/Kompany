"""codex loop vehicle — ``codex exec --json`` headless sessions.

The runner moved to ``fei2_agent_core.harness.codex_runner`` (ADR-0012). The core
has no pricing table, so this module binds Kompany's (``kompany.llm.models``) and
keeps the old import path and signatures (``CodexRunner(model, timeout_seconds)``,
``estimate_turn_cost(model, usage)``) unchanged.
"""

from __future__ import annotations

from typing import Any

from fei2_agent_core.harness import codex_runner as _core
from fei2_agent_core.harness.codex_runner import CACHED_INPUT_RATE
from fei2_agent_core.harness.runner_utils import DEFAULT_TIMEOUT_SECONDS
from kompany.llm.models import estimate_cost

__all__ = ["CACHED_INPUT_RATE", "CodexRunner", "estimate_turn_cost"]


def estimate_turn_cost(model: str, usage: dict[str, Any]) -> float:
    """Estimated USD for one ``turn.completed.usage`` payload (Kompany pricing)."""
    return _core.estimate_turn_cost(model, usage, estimate_cost)


class CodexRunner(_core.CodexRunner):
    """OpenAI-subscription loop vehicle: ChatGPT login → codex CLI, priced by Kompany."""

    def __init__(self, model: str, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        super().__init__(model, timeout_seconds, cost_estimator=estimate_cost)

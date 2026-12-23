"""The shared core's view of a plugin ``ToolContext`` (contract 1.4.0, ADR-0012).

``fei2_agent_core.ToolContext`` is what a tool written for any host receives.
Kompany's plugin ``ToolContext`` is not changed to satisfy it — a plugin may
subclass it, assign any attribute on it, or declare a field of any name, so its
attribute namespace stays exactly as shipped. This function builds the core view
next to it instead.
"""

from __future__ import annotations

from fei2_agent_core import BasicToolContext

from kompany.plugins.contract import ToolContext


def as_core_context(ctx: ToolContext) -> BasicToolContext:
    """A snapshot of ``ctx`` as the core's generic ``ToolContext``.

    ``workspace_id`` is ``company_id``. Kompany books spend through its own
    ledger and has no core-typed memory or grant seams yet, so ``cost_sink`` and
    ``memory`` are ``None`` and ``grants`` is empty; core-aware tools must
    tolerate that, as plugins tolerate ``None`` for every optional seam.
    """
    return BasicToolContext(run_id=ctx.run_id, workspace_id=ctx.company_id, project_id=ctx.project_id)

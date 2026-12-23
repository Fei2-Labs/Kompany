"""Contract checks for a host's tool context.

Each check takes a factory `make(run_id)` returning the host's context for a run that
has none of the optional seams set up.
"""

from __future__ import annotations

from typing import Callable

from ..tool_context import ToolContext
from ._fixtures import check

ToolContextFactory = Callable[[str], object]


def check_context_satisfies_the_core_protocol(make: ToolContextFactory) -> None:
    ctx = make("run-1")
    check(isinstance(ctx, ToolContext), "the context must expose every attribute of the core ToolContext")
    check(ctx.run_id == "run-1", "the context must carry the run id it was built with")


def check_absent_seams_are_none_or_empty(make: ToolContextFactory) -> None:
    ctx = make("run-1")
    check(ctx.workspace_id is None and ctx.project_id is None, "an unscoped run has no workspace or project")
    check(ctx.cost_sink is None and ctx.memory is None, "a seam the host does not provide must read as None")
    check(len(ctx.grants) == 0, "a host without grants reports none, never raises")


TOOL_CONTEXT_CHECKS: dict[str, Callable[..., None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (check_context_satisfies_the_core_protocol, check_absent_seams_are_none_or_empty)
}

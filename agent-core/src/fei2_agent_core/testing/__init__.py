"""Contract test kit: run these checks against your own implementation.

Every `*_CHECKS` registry maps a check name to a plain function that raises
`AssertionError` on a violation, so it works with pytest, unittest or a bare loop.
Stateful contracts (`WORK_STORE_CHECKS`, `MEMORY_STORE_CHECKS`, `COST_SINK_CHECKS`,
`EXECUTOR_CHECKS`) take a zero-argument factory that returns a fresh instance;
`TOOL_CONTEXT_CHECKS` take a factory `make(run_id) -> context`.
Rule contracts (`GRANT_CHECKS`, `APPROVAL_CHECKS`, `METRIC_CHECKS`, `ORIGIN_CHECKS`) run against the
reference functions by default; pass your own implementation to test it instead.

    import pytest
    from fei2_agent_core.testing import WORK_STORE_CHECKS

    @pytest.mark.parametrize("name", WORK_STORE_CHECKS)
    def test_my_store_honours_the_contract(name):
        WORK_STORE_CHECKS[name](lambda: MySqliteWorkStore(":memory:"))
"""

from .cost import COST_SINK_CHECKS
from .executor import EXECUTOR_CHECKS
from .memory import MEMORY_STORE_CHECKS
from .metrics import METRIC_CHECKS
from .policy import APPROVAL_CHECKS, GRANT_CHECKS, ORIGIN_CHECKS
from .tool_context import TOOL_CONTEXT_CHECKS
from .work import WORK_STORE_CHECKS

__all__ = [
    "APPROVAL_CHECKS",
    "COST_SINK_CHECKS",
    "EXECUTOR_CHECKS",
    "GRANT_CHECKS",
    "MEMORY_STORE_CHECKS",
    "METRIC_CHECKS",
    "ORIGIN_CHECKS",
    "TOOL_CONTEXT_CHECKS",
    "WORK_STORE_CHECKS",
]

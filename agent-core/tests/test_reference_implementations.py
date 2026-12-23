"""The contract kit, run against the in-memory reference implementations."""

import pytest

from fei2_agent_core import BasicToolContext, InMemoryCostSink, InMemoryExecutor, InMemoryMemoryStore, InMemoryWorkStore
from fei2_agent_core.roles import SeatKind
from fei2_agent_core.testing import (
    APPROVAL_CHECKS,
    COST_SINK_CHECKS,
    EXECUTOR_CHECKS,
    GRANT_CHECKS,
    MEMORY_STORE_CHECKS,
    METRIC_CHECKS,
    ORIGIN_CHECKS,
    TOOL_CONTEXT_CHECKS,
    WORK_STORE_CHECKS,
)


@pytest.mark.parametrize("name", WORK_STORE_CHECKS)
def test_work_store(name):
    WORK_STORE_CHECKS[name](InMemoryWorkStore)


@pytest.mark.parametrize("name", MEMORY_STORE_CHECKS)
def test_memory_store(name):
    MEMORY_STORE_CHECKS[name](InMemoryMemoryStore)


@pytest.mark.parametrize("name", COST_SINK_CHECKS)
def test_cost_sink(name):
    COST_SINK_CHECKS[name](InMemoryCostSink)


@pytest.mark.parametrize("kind", list(SeatKind))
@pytest.mark.parametrize("name", EXECUTOR_CHECKS)
def test_executor(name, kind):
    EXECUTOR_CHECKS[name](lambda: InMemoryExecutor(kind=kind))


@pytest.mark.parametrize("name", GRANT_CHECKS)
def test_grant_rules(name):
    GRANT_CHECKS[name]()


@pytest.mark.parametrize("name", ORIGIN_CHECKS)
def test_origin_rules(name):
    ORIGIN_CHECKS[name]()


@pytest.mark.parametrize("name", METRIC_CHECKS)
def test_metric_rules(name):
    METRIC_CHECKS[name]()


@pytest.mark.parametrize("name", APPROVAL_CHECKS)
def test_approval_rules(name):
    APPROVAL_CHECKS[name]()


@pytest.mark.parametrize("name", TOOL_CONTEXT_CHECKS)
def test_tool_context(name):
    TOOL_CONTEXT_CHECKS[name](lambda run_id: BasicToolContext(run_id=run_id))

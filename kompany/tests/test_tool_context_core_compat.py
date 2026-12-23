"""The plugin ``ToolContext`` stays exactly as 1.1.0 shipped it and also satisfies the core's.

ADR-0012 phase 3 step 4 (contract 1.4.0). Plugins construct, subclass and read this
dataclass; the structural link to ``fei2_agent_core.ToolContext`` must not change any of it.
"""

from __future__ import annotations

import dataclasses

import pytest
from fei2_agent_core import ToolContext as CoreToolContext
from fei2_agent_core.testing import TOOL_CONTEXT_CHECKS

import kompany.plugins
import kompany.plugins.contract
from kompany.plugins import ToolContext

# (name, type annotation as written, has default, default) — the 1.1.0 shape.
SHAPE = [
    ("run_id", "str", False, None),
    ("ledger", "Any", False, None),
    ("audit", "Any", False, None),
    ("credentials", "Any", False, None),
    ("settings", "Any", False, None),
    ("company_id", "str | None", True, None),
    ("project_id", "str | None", True, None),
    ("documents", "Any", True, None),
    ("artifacts", "Any", True, None),
    ("approvals", "Any", True, None),
    ("journal", "Any", True, None),
    ("events", "Any", True, None),
]


def test_import_paths_are_one_class():
    assert kompany.plugins.ToolContext is kompany.plugins.contract.ToolContext is ToolContext
    assert ToolContext.__module__ == "kompany.plugins.contract"


def test_fields_keep_their_names_order_types_and_defaults():
    fields = dataclasses.fields(ToolContext)
    assert [
        (
            f.name,
            f.type,
            f.default is not dataclasses.MISSING,
            None if f.default is dataclasses.MISSING else f.default,
        )
        for f in fields
    ] == SHAPE
    assert dataclasses.is_dataclass(ToolContext) and ToolContext.__mro__[1] is object
    assert ToolContext.__dataclass_params__.frozen is False


def test_positional_construction_keeps_its_order():
    ctx = ToolContext(
        "run", "ledger", "audit", "creds", "settings",
        "company", "project", "docs", "arts", "approvals", "journal", "events",
    )
    assert [getattr(ctx, name) for name, *_ in SHAPE] == [
        "run", "ledger", "audit", "creds", "settings",
        "company", "project", "docs", "arts", "approvals", "journal", "events",
    ]
    short = ToolContext("run", 1, 2, 3, 4)
    assert (short.company_id, short.project_id, short.documents, short.events) == (None,) * 4


def test_keyword_construction_as_kompany_does_it():
    # kompany.core.tool_actions.build_tool_context
    ctx = ToolContext(
        run_id="r",
        ledger=1,
        audit=2,
        credentials=None,
        settings=4,
        project_id="p",
        documents=object(),
        artifacts=None,
        approvals=None,
        journal=None,
        events=object(),
    )
    assert ctx.run_id == "r" and ctx.company_id is None and ctx.project_id == "p"
    with pytest.raises(TypeError):
        ToolContext(ledger=1, audit=2, credentials=3, settings=4)  # run_id stays required
    with pytest.raises(TypeError):
        ToolContext("r", 1, 2, 3, 4, workspace_id="w")  # a view, not a constructor argument


def test_instances_stay_mutable_comparable_and_isinstance():
    ctx = ToolContext("r", 1, 2, 3, 4)
    ctx.project_id = "p"
    assert ctx.project_id == "p"
    assert ctx == dataclasses.replace(ctx) and ctx != dataclasses.replace(ctx, run_id="x")
    assert isinstance(ctx, ToolContext)
    assert "workspace_id" not in repr(ctx) and "grants" not in repr(ctx)
    assert set(dataclasses.asdict(ctx)) == {name for name, *_ in SHAPE}


def test_a_plugin_subclass_keeps_working():
    @dataclasses.dataclass
    class MyContext(ToolContext):
        extra: str = "x"

    ctx = MyContext("r", 1, 2, 3, 4, "co", extra="e")
    assert (ctx.company_id, ctx.extra, ctx.workspace_id) == ("co", "e", "co")


def test_it_satisfies_the_core_tool_context():
    ctx = ToolContext("r", 1, 2, 3, 4, company_id="co", project_id="p")
    assert isinstance(ctx, CoreToolContext)
    assert (ctx.workspace_id, ctx.project_id, ctx.cost_sink, ctx.memory, ctx.grants) == ("co", "p", None, None, ())
    ctx.company_id = "other"
    assert ctx.workspace_id == "other"  # a live view, not a copy


@pytest.mark.parametrize("name", TOOL_CONTEXT_CHECKS)
def test_core_tool_context_contract_kit(name):
    TOOL_CONTEXT_CHECKS[name](lambda run_id: ToolContext(run_id, None, None, None, None))

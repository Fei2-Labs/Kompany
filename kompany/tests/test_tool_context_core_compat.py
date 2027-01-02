"""The plugin ``ToolContext`` keeps its 1.1.0 fields and order; the core view is built beside it.

ADR-0012 phase 3 step 4 (contract 1.4.0). Plugins construct, subclass and read this
dataclass and may use any attribute name on it, so the core view is never added to
its namespace — ``as_core_context`` gives the core's ``ToolContext`` without touching it.
Contract 1.6.0 appends one optional field, ``outward``, after the 1.1.0 fields.
"""

from __future__ import annotations

import dataclasses

import pytest
from fei2_agent_core import BasicToolContext
from fei2_agent_core import ToolContext as CoreToolContext
from fei2_agent_core.testing import TOOL_CONTEXT_CHECKS

import kompany.plugins
import kompany.plugins.contract
from kompany.plugins import ToolContext
from kompany.plugins.core_context import as_core_context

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
    ("outward", "Any", True, None),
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
        None,
    ]
    short = ToolContext("run", 1, 2, 3, 4)
    assert (short.company_id, short.project_id, short.documents, short.events) == (None,) * 4
    assert short.outward is None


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


def test_the_class_namespace_holds_only_the_fields():
    public = {k for k in vars(ToolContext) if not k.startswith("_")}
    assert public == {name for name, _t, has_default, _d in SHAPE if has_default}
    for name in ("workspace_id", "cost_sink", "memory", "grants", "as_core_context"):
        assert not hasattr(ToolContext, name), name
        assert not hasattr(ToolContext("r", 1, 2, 3, 4), name), name


@pytest.mark.parametrize("name", ["workspace_id", "cost_sink", "memory", "grants"])
def test_a_plugin_subclass_may_declare_a_default_factory_field_of_any_name(name):
    Sub = dataclasses.make_dataclass(
        "Sub", [(name, list, dataclasses.field(default_factory=list))], bases=(ToolContext,)
    )
    ctx, other = Sub("r", 1, 2, 3, 4, "co"), Sub("r", 1, 2, 3, 4)
    assert getattr(ctx, name) == [] and ctx.company_id == "co"
    getattr(ctx, name).append(1)
    assert getattr(other, name) == []  # a per-instance default, not a shared one


def test_default_factory_subclass_written_the_usual_way():
    @dataclasses.dataclass
    class MyCtx(ToolContext):
        grants: list = dataclasses.field(default_factory=list)
        memory: dict = dataclasses.field(default_factory=dict)
        workspace_id: str = "w"
        cost_sink: object = None

    ctx = MyCtx("r", 1, 2, 3, 4)
    assert (ctx.grants, ctx.memory, ctx.workspace_id, ctx.cost_sink) == ([], {}, "w", None)


@pytest.mark.parametrize("name", ["workspace_id", "cost_sink", "memory", "grants", "extra"])
def test_instance_attributes_of_any_name_can_still_be_assigned(name):
    ctx = ToolContext("r", 1, 2, 3, 4)
    marker = object()
    setattr(ctx, name, marker)
    assert getattr(ctx, name) is marker
    assert name not in {f.name for f in dataclasses.fields(ctx)}


def test_a_plugin_subclass_keeps_working():
    @dataclasses.dataclass
    class MyContext(ToolContext):
        extra: str = "x"

    ctx = MyContext("r", 1, 2, 3, 4, "co", extra="e")
    assert (ctx.company_id, ctx.extra) == ("co", "e")


def test_the_core_view():
    ctx = ToolContext("r", 1, 2, 3, 4, company_id="co", project_id="p")
    view = as_core_context(ctx)
    assert isinstance(view, BasicToolContext) and isinstance(view, CoreToolContext)
    assert (view.run_id, view.workspace_id, view.project_id) == ("r", "co", "p")
    assert (view.cost_sink, view.memory, view.grants) == (None, None, ())
    assert not isinstance(ctx, CoreToolContext)  # the plugin class itself is untouched


@pytest.mark.parametrize("name", TOOL_CONTEXT_CHECKS)
def test_core_tool_context_contract_kit(name):
    TOOL_CONTEXT_CHECKS[name](lambda run_id: as_core_context(ToolContext(run_id, None, None, None, None)))

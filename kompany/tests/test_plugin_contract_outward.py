"""Contract 1.6.0: Tools enqueue outward actions, Integrations bind to services,
OutwardExecutors receive payload + ToolContext."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from kompany.channels.outbox import OutboxStore, enqueue_outward
from kompany.core import outward_lane as outward_lane_mod
from kompany.core.engine import KompanyEngine
from kompany.core.lane_registry import LaneRegistry
from kompany.core.outward_lane import OutwardLane
from kompany.core.outward_preflight import PreflightResult
from kompany.core.tool_actions import bind_integrations, build_tool_context
from kompany.plugins import (
    __contract_version__,
    AutonomyTier,
    CostEstimate,
    Integration,
    OutwardExecutor,
    OutwardHandle,
    SideEffect,
    Tool,
    ToolContext,
)
from kompany.plugins.loader import bind_integrations as loader_bind_integrations
from kompany.state.approvals import ApprovalRequests
from kompany.state.audit import AuditLog
from kompany.state.database import Database
from kompany.state.health_events import HealthEvents


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _PolicyStore:
    def __init__(self):
        self._modes: dict[str, str] = {}

    def set_mode(self, action_class, mode):
        self._modes[action_class] = mode

    def get(self, action_class):
        return self._modes.get(action_class, "gated")


class _Runtime:
    def get(self):
        return {}


class _FakeEngine:
    def __init__(self, tmp_path):
        self.db = Database(tmp_path)
        self.ledger = None
        self.credentials = SimpleNamespace(get=lambda key: None)
        self.audit = AuditLog(self.db)
        self.approvals = ApprovalRequests(self.db)
        self.health_events = HealthEvents(self.db)
        self.outward_policies = _PolicyStore()
        self.lane_registry = LaneRegistry(self.db)
        self.lane_registry.ensure_default()
        self.outward_executors: list = []
        self.settings = SimpleNamespace(outward_auto_cost_cap_usd=0.0)
        self.runtime = _Runtime()
        self.plugin_integrations = []

    def get_company_state(self):
        return {"name": "Acme"}


class _LegacyExecutor:
    channel = "x"
    kind = "legacy"
    executor_id = "test.legacy"

    def __init__(self):
        self.calls: list[dict] = []

    def execute(self, action):
        self.calls.append(dict(action))
        return {"ok": True, "detail": "legacy", "external_ref": "legacy-1"}


class _CtxExecutor:
    channel = "x"
    kind = "ctx"
    executor_id = "test.ctx"

    def __init__(self):
        self.calls: list[tuple[dict, ToolContext]] = []

    def execute(self, action, ctx):
        self.calls.append((dict(action), ctx))
        return {"ok": True, "detail": "posted", "external_ref": "post-1"}


def _auto_preflight(monkeypatch):
    monkeypatch.setattr(
        outward_lane_mod,
        "run_preflight",
        lambda engine, action: PreflightResult(ok=True, passed=["all"]),
    )


def _payload():
    return {
        "title": "Launch day",
        "media": ["s3://assets/cover.png"],
        "platforms": {"x": {"reply_settings": "everyone"}, "linkedin": {"visibility": "public"}},
    }


def _enqueue_with_handle(engine, *, key="brand:launch:x:v3", payload=None, channel="x"):
    ctx = build_tool_context(engine)
    return ctx, ctx.outward.enqueue(
        channel,
        "Launch day is here",
        payload=payload,
        action_class="published_content",
        deliverable_class="published_content",
        side_effect="external_action",
        estimated_cost_usd=0.0,
        source="plugin:branding",
        idempotency_key=key,
    )


# ---------------------------------------------------------------------------
# ToolContext.outward
# ---------------------------------------------------------------------------


def test_tool_can_enqueue_outward_with_explicit_idempotency_key(tmp_path):
    engine = _FakeEngine(tmp_path)
    ctx, first = _enqueue_with_handle(engine, payload=_payload())

    assert isinstance(ctx, ToolContext)
    assert isinstance(ctx.outward, OutwardHandle)
    assert first["status"] == "queued"
    assert first["idempotency_key"] == "brand:launch:x:v3"
    assert first["action_class"] == "published_content"
    assert first["side_effect"] == "external_action"
    assert first["payload"] == _payload()

    # Re-enqueueing a live key returns the existing row (no second send).
    second = ctx.outward.enqueue(
        "x",
        "Reworded retry",
        action_class="published_content",
        idempotency_key="brand:launch:x:v3",
    )
    assert second["id"] == first["id"]
    assert second["text"] == "Launch day is here"
    assert len(OutboxStore(engine.db).list(limit=50)) == 1


def test_without_a_lane_outward_is_none_and_nothing_is_queued(tmp_path):
    ctx = build_tool_context(
        SimpleNamespace(db=None, ledger=None, audit=None, settings=None)
    )
    assert ctx.outward is None
    no_lane = build_tool_context(
        SimpleNamespace(
            db=object(), outward_lane=None, ledger=None, audit=None, settings=None
        )
    )
    assert no_lane.outward is None
    assert ToolContext("r", 1, 2, 3, 4).outward is None

    class _NoLaneTool(Tool):
        name = "test.no_lane"
        description = "tolerates no outward lane"
        side_effect = SideEffect.WRITE_LOCAL
        autonomy_tier = AutonomyTier.AUTO

        def estimate_cost(self, inputs):
            return CostEstimate()

        def execute(self, inputs, tool_ctx):
            if tool_ctx.outward is not None:  # pragma: no cover - must not run
                tool_ctx.outward.enqueue("x", "unexpected")
            return {"ok": True}

    class _Empty(BaseModel):
        pass

    out = _NoLaneTool().execute(_Empty(), ctx)
    assert out == {"ok": True}
    assert OutboxStore(Database(tmp_path)).list(limit=10) == []


# ---------------------------------------------------------------------------
# Structured payload round-trip + executor ToolContext
# ---------------------------------------------------------------------------


def test_payload_and_tool_context_reach_two_arg_executor(tmp_path, monkeypatch):
    engine = _FakeEngine(tmp_path)
    engine.outward_policies.set_mode("published_content", "auto")
    executor = _CtxExecutor()
    engine.outward_executors = [executor]
    _auto_preflight(monkeypatch)
    ctx, row = _enqueue_with_handle(engine, payload=_payload())

    actions = OutwardLane(engine, engine.lane_registry).dispatch_once()

    assert actions == [f"outward_sent:{row['id']}"]
    action, passed_ctx = executor.calls[0]
    assert action["id"] == row["id"]
    assert action["channel"] == "x"
    assert action["payload"] == _payload()
    assert isinstance(passed_ctx, ToolContext)
    assert passed_ctx.outward is not None
    assert passed_ctx.credentials is engine.credentials
    assert passed_ctx.ledger is engine.ledger
    assert passed_ctx.audit is engine.audit
    sent = OutboxStore(engine.db).get(row["id"])
    assert sent["status"] == "sent" and sent["external_ref"] == "post-1"


def test_legacy_one_arg_executor_still_works_and_plain_rows_have_no_payload(
    tmp_path, monkeypatch
):
    engine = _FakeEngine(tmp_path)
    engine.outward_policies.set_mode("ai_voice_post", "auto")
    executor = _LegacyExecutor()
    engine.outward_executors = [executor]
    _auto_preflight(monkeypatch)
    row = enqueue_outward(
        engine,
        channel="x",
        text="plain text action",
        action_class="ai_voice_post",
        deliverable_class="published_content",
    )
    assert row["payload"] is None

    actions = OutwardLane(engine, engine.lane_registry).dispatch_once()

    assert actions == [f"outward_sent:{row['id']}"]
    assert executor.calls[0]["id"] == row["id"]
    assert executor.calls[0]["payload"] is None
    assert OutboxStore(engine.db).get(row["id"])["status"] == "sent"


def test_legacy_one_arg_executor_receives_payload_in_row(tmp_path, monkeypatch):
    engine = _FakeEngine(tmp_path)
    engine.outward_policies.set_mode("published_content", "auto")
    executor = _LegacyExecutor()
    engine.outward_executors = [executor]
    _auto_preflight(monkeypatch)
    _, row = _enqueue_with_handle(engine, payload=_payload())

    OutwardLane(engine, engine.lane_registry).dispatch_once()

    assert executor.calls[0]["payload"] == _payload()
    assert OutboxStore(engine.db).get(row["id"])["status"] == "sent"


def test_payload_does_not_bypass_gated_mode_or_approval(tmp_path, monkeypatch):
    engine = _FakeEngine(tmp_path)
    executor = _CtxExecutor()
    engine.outward_executors = [executor]
    _, row = _enqueue_with_handle(engine, payload=_payload())

    actions = OutwardLane(engine, engine.lane_registry).dispatch_once()

    assert actions == [f"outward_parked:{row['id']}"]
    assert executor.calls == []
    assert OutboxStore(engine.db).get(row["id"])["status"] == "parked"
    parked = [
        r for r in engine.approvals.list_pending()
        if r.action_type == "outward_action"
    ]
    assert len(parked) == 1 and parked[0].payload["outbox_id"] == row["id"]


def test_outward_executor_abc_has_the_optional_context_parameter():
    class Ex(OutwardExecutor):
        def execute(self, action):
            return {"ok": True}

    assert Ex().execute({}) == {"ok": True}


# ---------------------------------------------------------------------------
# Integration.bind lifecycle
# ---------------------------------------------------------------------------

class _DummyTool(Tool):
    name = "bound.echo"
    description = "echo"
    side_effect = SideEffect.READ
    autonomy_tier = AutonomyTier.AUTO

    def estimate_cost(self, inputs):
        return CostEstimate()

    def execute(self, inputs, ctx):
        return {"ok": True}


class _BoundIntegration(Integration):
    integration_id = "bound_test"
    display_name = "Bound"

    def __init__(self):
        self.bind_calls: list[ToolContext] = []

    def bind(self, services):
        self.bind_calls.append(services)

    def tools(self):
        return [_DummyTool()] if self.bind_calls else []


class _PlainIntegration(Integration):
    integration_id = "plain_test"
    display_name = "Plain"

    def tools(self):
        return [_DummyTool()]


def test_integration_bind_called_once_per_load_with_tool_context(monkeypatch):
    bound = _BoundIntegration()
    plain = _PlainIntegration()
    monkeypatch.setattr(
        "kompany.plugins.loader.discover",
        lambda: {"integration": [bound, plain]},
    )
    engine = KompanyEngine()

    assert len(bound.bind_calls) == 1
    services = bound.bind_calls[0]
    assert isinstance(services, ToolContext)
    assert services.ledger is engine.ledger
    assert services.audit is engine.audit
    assert services.documents is engine.documents
    assert services.artifacts is engine.artifacts
    assert services.approvals is engine.approvals
    assert services.journal is engine.journal
    assert services.events is not None
    assert isinstance(services.outward, OutwardHandle)
    assert engine.integration_bind_errors == []
    assert engine.plugin_integrations == [bound, plain]
    # The same bound integration instances back the tool inventory.
    assert "bound.echo" in {t["name"] for t in engine.tools_list()}
    assert {i["integration_id"] for i in engine.integrations_list()} == {
        "bound_test",
        "plain_test",
    }


def test_integration_without_bind_override_loads_unchanged():
    plain = _PlainIntegration()
    services = ToolContext("r", 1, 2, 3, 4)
    assert plain.bind(services) is None
    assert loader_bind_integrations([plain], services) == []


def test_integration_bind_failure_is_contained_and_audited(tmp_path, monkeypatch):
    class _BrokenIntegration(Integration):
        integration_id = "broken_test"
        display_name = "Broken"

        def bind(self, services):
            raise RuntimeError("no store")

        def tools(self):
            return []

    engine = _FakeEngine(tmp_path)
    broken = _BrokenIntegration()
    errors = loader_bind_integrations([broken], build_tool_context(engine))
    assert errors == [("broken_test", "RuntimeError('no store')")]

    monkeypatch.setattr(
        "kompany.plugins.loader.registered",
        lambda kind: [broken] if kind == "integration" else [],
    )
    integrations, reported = bind_integrations(engine)
    assert integrations == [broken]
    assert reported == [("broken_test", "RuntimeError('no store')")]
    events = [e["event_type"] for e in engine.audit.recent(limit=20)]
    assert "plugin.bind_failed" in events
    assert __contract_version__ == "1.6.0"

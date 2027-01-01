"""A failed approved tool action must not look executed (#179).

Covers the approval payload (``last_attempt`` without ``effect_applied``),
the approval's ``execution_state``, retry on a second approve, and the
observation an agent gets when a policy auto-approves the action.
"""

from __future__ import annotations

import pytest

from kompany.core.agent_tools.base import ToolContext
from kompany.core.agent_tools.chat_registry import IntegrationToolAdapter
from kompany.core.agent_tools.registry import ToolRegistry
from kompany.core.approval_identity import Actor
from tests.test_tool_actions import _SendTool, _StructuredOut, engine  # noqa: F401

ROLE = "linkedin_growth"


@pytest.fixture()
def structured(monkeypatch):
    """Make ``test.send`` return a structured status chosen by the test."""
    state = {"status": "failed", "calls": 0}

    def _execute(self, inputs, ctx):
        state["calls"] += 1
        return _StructuredOut(status=state["status"], detail=f"status {state['status']}")

    monkeypatch.setattr(_SendTool, "execute", _execute)
    return state


def _auto_policy(engine):  # noqa: F811
    engine.set_tool_policy(ROLE, "test.send", allowed=True, requires_approval=False, actor=Actor("dashboard"))


def _dispatch(engine):  # noqa: F811
    registry = ToolRegistry([IntegrationToolAdapter(_SendTool())])
    ctx = ToolContext(engine=engine, extra={"agent_role": ROLE})
    return registry.dispatch("test_send", {"text": "hi"}, ctx), ctx


def test_failed_action_records_last_attempt_without_effect_applied(engine):  # noqa: F811
    # No credential in the vault: the send fails.
    card = engine.propose_action("test.send", {"text": "hi"}, summary="Send")
    res = engine.approve_request(card["id"], actor=Actor("dashboard"))

    assert res["effect"]["status"] == "failed"
    assert res["effect"]["attempt_status"] == "failed"
    stored = engine.approvals.get(card["id"])
    assert stored.status.value == "approved"
    assert not stored.payload.get("effect_applied")
    assert "result" not in stored.payload
    attempt = stored.payload["last_attempt"]
    assert attempt["status"] == "failed"
    assert "missing credential" in attempt["result"]["detail"]
    assert attempt["at"]

    shown = engine.get_approval(card["id"])
    assert shown["execution_state"].startswith("failed: approved, but the action did not run")
    comments = [c.body for c in engine.approvals.list_comments(card["id"])]
    assert not any(body.startswith("Executed") for body in comments)


def test_failed_action_retries_on_second_approve(engine):  # noqa: F811
    card = engine.propose_action("test.send", {"text": "hi"}, summary="Send")
    engine.approve_request(card["id"], actor=Actor("dashboard"))
    assert _SendTool.calls == []

    engine.credentials.set("custom_api_key", "k123")
    res = engine.approve_request(card["id"], actor=Actor("dashboard"))

    assert res["effect"]["status"] == "executed"
    assert _SendTool.calls == ["hi"]
    stored = engine.approvals.get(card["id"])
    assert stored.payload["effect_applied"] is True
    assert stored.payload["last_attempt"]["status"] == "executed"
    assert engine.get_approval(card["id"])["execution_state"].startswith("executed")


def test_skipped_action_is_recorded_as_skipped(engine, structured):  # noqa: F811
    structured["status"] = "skipped"
    card = engine.propose_action("test.send", {"text": "hi"}, summary="Send")
    res = engine.approve_request(card["id"], actor=Actor("dashboard"))

    assert res["effect"]["status"] == "failed"
    assert res["effect"]["attempt_status"] == "skipped"
    stored = engine.approvals.get(card["id"])
    assert not stored.payload.get("effect_applied")
    assert stored.payload["last_attempt"]["status"] == "skipped"
    assert engine.get_approval(card["id"])["execution_state"].startswith("skipped:")


def test_successful_action_is_unchanged(engine):  # noqa: F811
    engine.credentials.set("custom_api_key", "k123")
    card = engine.propose_action("test.send", {"text": "hi"}, summary="Send")
    res = engine.approve_request(card["id"], actor=Actor("dashboard"))

    assert res["effect"]["status"] == "executed"
    assert res["tool_result"]["ok"] is True
    stored = engine.approvals.get(card["id"])
    assert stored.payload["effect_applied"] is True
    assert stored.payload["result"]["ok"] is True
    again = engine.approve_request(card["id"], actor=Actor("dashboard"))
    assert again["effect"]["status"] == "already_applied"
    assert _SendTool.calls == ["hi"]


def test_pending_card_has_no_execution_state(engine):  # noqa: F811
    card = engine.propose_action("test.send", {"text": "hi"}, summary="Send")
    assert engine.get_approval(card["id"])["execution_state"] is None


def test_auto_approved_failure_tells_agent_failed(engine):  # noqa: F811
    _auto_policy(engine)
    observation, ctx = _dispatch(engine)

    assert observation.startswith("FAILED: test.send was auto-approved")
    assert "did NOT run" in observation
    assert "missing credential" in observation
    assert "EXECUTED" not in observation
    assert "pending_approval_ids" not in ctx.extra


def test_auto_approved_skip_tells_agent_skipped(engine, structured):  # noqa: F811
    structured["status"] = "skipped"
    _auto_policy(engine)
    observation, _ = _dispatch(engine)

    assert observation.startswith("SKIPPED: test.send was auto-approved")
    assert "EXECUTED" not in observation


def test_auto_approved_success_tells_agent_executed(engine):  # noqa: F811
    engine.credentials.set("custom_api_key", "k123")
    _auto_policy(engine)
    observation, _ = _dispatch(engine)

    assert observation.startswith("EXECUTED: test.send was auto-approved")
    assert _SendTool.calls == ["hi"]


def test_rest_status_list_shows_execution_state(engine, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    from kompany.interfaces import api as api_module

    monkeypatch.setattr(api_module, "_engine", engine, raising=False)
    failed = engine.propose_action("test.send", {"text": "a"}, summary="Send a")
    engine.approve_request(failed["id"], actor=Actor("dashboard"))
    engine.credentials.set("custom_api_key", "k123")
    ok = engine.propose_action("test.send", {"text": "b"}, summary="Send b")
    engine.approve_request(ok["id"], actor=Actor("dashboard"))

    rows = {
        r["id"]: r
        for r in TestClient(api_module.app).get("/approvals", params={"status": "approved"}).json()
    }
    assert rows[failed["id"]]["execution_state"].startswith("failed:")
    assert rows[ok["id"]]["execution_state"].startswith("executed")

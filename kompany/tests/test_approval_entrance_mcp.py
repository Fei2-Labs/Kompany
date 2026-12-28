"""MCP and SDK callers cannot release anything that waits for a person.

B3: every MCP approval tool, the MCP remote command and the SDK are refused
for every card type, with an audit row, and the card stays pending.
B6: loosening a tool policy is refused without the founder; tightening works.
B7: GO for a waiting session is refused from MCP; Telegram GO from an allowed
chat works as before and from any other chat it does not.
Rejecting and reading stay open to everyone.
"""

from __future__ import annotations

import pytest

from kompany.core.directive import Directive, DirectiveResult
from kompany.core.engine import KompanyEngine
from kompany.interfaces.mcp_dispatch import dispatch_tool
from kompany.state.models import SessionStatus
from tests.approval_cards import (
    CARD_TYPES,
    audit_rows,
    file_card,
    refused_for,
    status,
)

ALLOWED_CHAT = "1001"
OTHER_CHAT = "2002"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.telegram_allowed_chat_ids = ALLOWED_CHAT
    return e


@pytest.fixture
def dispatched(engine, monkeypatch):
    """Replace the real run of a held directive with a recorder."""
    calls: list[str] = []

    def fake_dispatch(self, session_id, raw_input, classification):
        calls.append(session_id)
        self.channel.update_session_state(session_id, SessionStatus.DISPATCHED)
        return DirectiveResult(
            directive=Directive(raw_input=raw_input),
            status="completed",
            message="done",
            session_id=session_id,
            agents_used=[],
            total_ai_cost=0.0,
        )

    monkeypatch.setattr(KompanyEngine, "_dispatch_gated", fake_dispatch)
    return calls


def _gated_session(engine):
    from kompany.agents.ceo import DirectiveClassification

    session = engine.channel.create_session()
    engine.channel.update_session_state(session.id, SessionStatus.GATED)
    classification = DirectiveClassification(
        directive_type="operational",
        reasoning="example",
        primary_squad="strategy",
        approval_tier="master",
        estimated_cost_eur=0.0,
        route="execute",
        execution_plan="Publish the example page.",
    )
    engine._stash_gated_directive(session.id, Directive(raw_input="publish"), classification)
    return session.id


def _is_error(result) -> bool:
    return isinstance(result, dict) and "error" in result


# --- B3: approval tools -----------------------------------------------------


@pytest.mark.parametrize("tool,extra", [("kompany_approve", {}), ("kompany_approval_approve", {"comment": "ok"})])
def test_mcp_approval_tools_refuse_every_card_type(engine, tool, extra):
    for kind in CARD_TYPES:
        aid = file_card(engine, kind)
        result = dispatch_tool(engine, tool, {"approval_id": aid, **extra})
        assert _is_error(result), kind
        assert status(engine, aid) == "pending", kind
        rows = refused_for(engine, aid)
        assert rows and rows[0]["entrance"] == "mcp", kind


@pytest.mark.parametrize("source,extra", [
    ("telegram", {"chat_id": ALLOWED_CHAT}),
    ("mobile", {"bearer_token": "example-mobile-token-000000000000"}),
])
def test_mcp_remote_command_cannot_approve(engine, source, extra):
    engine.settings.mobile_remote_token = "example-mobile-token-000000000000"
    for kind in CARD_TYPES:
        aid = file_card(engine, kind)
        result = dispatch_tool(engine, "kompany_remote_command", {"source": source, "text": f"approve {aid}", **extra})
        assert result.get("status") != "executed" or "error" in result, kind
        assert status(engine, aid) == "pending", kind
        assert refused_for(engine, aid), kind


def test_mcp_cannot_execute_an_approved_packet_or_release_a_delivery(engine):
    from kompany.core.approval_identity import Actor

    for kind, tool in (
        ("decision_chain_execution", "kompany_execute_decision_packet"),
        ("delivery_approval", "kompany_release_delivery"),
    ):
        aid = file_card(engine, kind)
        engine.approve_request(aid, actor=Actor("dashboard"))
        result = dispatch_tool(engine, tool, {"approval_id": aid})
        assert _is_error(result), tool
        assert refused_for(engine, aid)[0]["entrance"] == "mcp"


def test_sdk_approval_is_refused_even_when_it_names_the_founder(engine):
    from kompany.core.approval_identity import ApprovalRefused
    from kompany.interfaces.sdk import Kompany

    sdk = Kompany()
    for kind in CARD_TYPES:
        aid = file_card(engine, kind)
        with pytest.raises(ApprovalRefused):
            sdk.approvals_ns.approve(aid, approved_by="master")
        with pytest.raises(ApprovalRefused):
            sdk.approve(aid)
        assert status(engine, aid) == "pending", kind
        assert refused_for(engine, aid)[0]["entrance"] == "sdk"


def test_mcp_can_still_reject_and_read(engine):
    aid = file_card(engine, "tool_action")
    assert dispatch_tool(engine, "kompany_approval_show", {"approval_id": aid})["id"] == aid
    assert any(r["id"] == aid for r in dispatch_tool(engine, "kompany_inbox", {}))
    out = dispatch_tool(engine, "kompany_reject", {"approval_id": aid, "reason": "not now"})
    assert out["status"] == "rejected"
    assert engine.approvals.get(aid).resolved_by == "mcp"


# --- S1 settings: chat ids, login tokens, vault key ------------------------

PROTECTED = ("telegram_chat_id", "telegram_allowed_chat_ids", "web_dashboard_token", "mobile_remote_token")


def test_mcp_cannot_change_who_may_log_in_or_chat(engine):
    for name in PROTECTED:
        assert _is_error(dispatch_tool(engine, "kompany_set_credential", {"name": name, "value": "example-value"})), name
        assert _is_error(dispatch_tool(engine, "kompany_delete_credential", {"name": name})), name
    assert _is_error(dispatch_tool(engine, "kompany_rotate_credential_key", {"new_vault_key": "x" * 44}))
    assert engine.settings.telegram_allowed_chat_ids == ALLOWED_CHAT
    # Other credentials are unaffected.
    assert not _is_error(dispatch_tool(engine, "kompany_set_credential", {"name": "custom_base_url", "value": "https://example.com"}))


# --- B6: tool policies ------------------------------------------------------


def test_mcp_cannot_loosen_a_tool_policy(engine):
    from kompany.core.approval_identity import Actor

    args = {"agent_role": "cmo", "tool_name": "email.send", "allowed": True, "requires_approval": False}
    assert _is_error(dispatch_tool(engine, "kompany_set_tool_policy", args))
    assert engine.tool_authorization.get("cmo", "email.send") is None

    engine.set_tool_policy("cmo", "email.send", True, requires_approval=True, actor=Actor("dashboard"))
    assert _is_error(dispatch_tool(engine, "kompany_set_tool_policy", args))
    assert engine.tool_authorization.get("cmo", "email.send").requires_approval is True
    assert any(d.get("action") == "policy_loosen" for d in audit_rows(engine, "approval.refused"))


def test_mcp_can_tighten_a_tool_policy(engine):
    from kompany.core.approval_identity import Actor

    engine.set_tool_policy("cmo", "email.send", True, requires_approval=False, actor=Actor("dashboard"))
    out = dispatch_tool(engine, "kompany_set_tool_policy", {
        "agent_role": "cmo", "tool_name": "email.send", "allowed": True, "requires_approval": True,
    })
    assert not _is_error(out)
    assert engine.tool_authorization.get("cmo", "email.send").requires_approval is True
    out = dispatch_tool(engine, "kompany_set_tool_policy", {
        "agent_role": "cmo", "tool_name": "email.send", "allowed": False,
    })
    assert not _is_error(out)
    assert engine.tool_authorization.get("cmo", "email.send").allowed is False


# --- B7: GO for a waiting session ------------------------------------------


def test_mcp_channel_go_is_refused(engine, dispatched):
    sid = _gated_session(engine)
    result = dispatch_tool(engine, "kompany_channel_go", {"session_id": sid})
    assert result["status"] == "refused"
    assert dispatched == []
    assert engine.channel.get_session(sid).state == SessionStatus.GATED


def test_mcp_go_reply_is_refused(engine, dispatched):
    sid = _gated_session(engine)
    result = dispatch_tool(engine, "kompany_directive", {"text": "GO", "session_id": sid})
    assert result["status"] == "refused"
    assert dispatched == []
    assert engine.channel.get_session(sid).state == SessionStatus.GATED


def _telegram_update(chat: str, text: str, update_id: int) -> dict:
    return {
        "update_id": update_id,
        "message": {"message_id": update_id, "chat": {"id": int(chat)}, "from": {"id": 7}, "text": text},
    }


def _map_chat_to_session(engine, chat: str, sid: str) -> None:
    from kompany.channels.context import DirectiveContext
    from kompany.remote import request_from_telegram_update
    from kompany.state.channel_sessions_map import ChannelSessionMapStore

    req = request_from_telegram_update(_telegram_update(chat, "x", 1))
    key = DirectiveContext(
        channel=req.source, account_id=req.account_id, chat_id=req.chat_id,
        thread_id=req.thread_id, sender_id=req.sender_id,
    ).session_key
    ChannelSessionMapStore(engine.db).set(key, sid)


def test_telegram_go_from_the_allowed_chat_still_works(engine, dispatched):
    from kompany.channels.telegram import TelegramWorker

    sid = _gated_session(engine)
    _map_chat_to_session(engine, ALLOWED_CHAT, sid)
    worker = TelegramWorker(engine, transport=lambda method, params: {"ok": True, "result": {"message_id": 1}})
    worker.handle_update(_telegram_update(ALLOWED_CHAT, "go", 11))
    assert dispatched == [sid]


def test_telegram_go_from_another_chat_does_nothing(engine, dispatched):
    from kompany.channels.telegram import TelegramWorker

    sid = _gated_session(engine)
    _map_chat_to_session(engine, OTHER_CHAT, sid)
    worker = TelegramWorker(engine, transport=lambda method, params: {"ok": True, "result": {"message_id": 1}})
    worker.handle_update(_telegram_update(OTHER_CHAT, "go", 12))
    assert dispatched == []
    assert engine.channel.get_session(sid).state == SessionStatus.GATED


def test_engine_checks_the_telegram_chat_itself(engine, dispatched):
    from kompany.core.approval_identity import Actor

    sid = _gated_session(engine)
    result = engine.channel_go(sid, actor=Actor("telegram", chat_id=OTHER_CHAT))
    assert result.status == "refused"
    assert dispatched == []
    result = engine.channel_go(sid, actor=Actor("telegram", chat_id=ALLOWED_CHAT))
    assert dispatched == [sid]

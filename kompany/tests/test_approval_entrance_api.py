"""Over HTTP, only the dashboard login cookie may approve.

B2: REST approve, /dashboard/action, GO and policy loosening with a Bearer
header or ``?token=`` are refused for every card type, with an audit row.
The login cookie still approves: in the web pages and in the desktop app,
which logs in with a form POST and then uses the cookie it got.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kompany.core.directive import Directive, DirectiveResult
from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.state.models import SessionStatus
from tests.approval_cards import CARD_TYPES, audit_rows, file_card, refused_for, status

TOKEN = "example-dashboard-token-0123456789abcdef"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.web_dashboard_token = TOKEN
    monkeypatch.setattr(api, "_engine", e)
    return e


@pytest.fixture
def client(engine):
    return TestClient(api.app, base_url="http://127.0.0.1:8000")


def _cookie() -> dict[str, str]:
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    return {"kompany_dashboard_session": _dashboard_session_value(TOKEN)}


BEARER = {"Authorization": f"Bearer {TOKEN}"}


def _approve_rest(client, aid, *, headers=None, params=None, cookies=None):
    client.cookies.clear()
    for k, v in (cookies or {}).items():
        client.cookies.set(k, v)
    return client.post(f"/approvals/{aid}/approve", json={}, headers=headers or {}, params=params or {})


def _approve_action(client, aid, *, headers=None, params=None, cookies=None):
    client.cookies.clear()
    for k, v in (cookies or {}).items():
        client.cookies.set(k, v)
    return client.post(
        "/dashboard/action", json={"action": "approve", "approval_id": aid},
        headers=headers or {}, params=params or {},
    )


@pytest.mark.parametrize("call", [_approve_rest, _approve_action])
@pytest.mark.parametrize("how", ["bearer", "query"])
def test_token_callers_cannot_approve_any_card(engine, client, call, how):
    kw = {"headers": BEARER} if how == "bearer" else {"params": {"token": TOKEN}}
    for kind in CARD_TYPES:
        aid = file_card(engine, kind)
        r = call(client, aid, **kw)
        assert r.status_code == 403, (kind, r.status_code, r.text)
        assert status(engine, aid) == "pending", kind
        assert refused_for(engine, aid)[0]["entrance"] == "api", kind


def test_cookie_plus_bearer_counts_as_a_token_caller(engine, client):
    aid = file_card(engine, "directive_execution")
    r = _approve_rest(client, aid, headers=BEARER, cookies=_cookie())
    assert r.status_code == 403
    assert status(engine, aid) == "pending"


@pytest.mark.parametrize("call", [_approve_rest, _approve_action])
def test_login_cookie_still_approves(engine, client, call):
    aid = file_card(engine, "directive_execution")
    r = call(client, aid, cookies=_cookie())
    assert r.status_code == 200, r.text
    assert status(engine, aid) == "approved"
    assert engine.approvals.get(aid).resolved_by == "dashboard"


def test_desktop_login_flow_gets_a_cookie_that_approves(engine, client):
    # The desktop app posts the token to the login form once and keeps the
    # cookie from the redirect; it never sends the token again.
    r = client.post("/dashboard/login", data={"dashboard_token": TOKEN, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303
    session = r.cookies.get("kompany_dashboard_session")
    assert session
    aid = file_card(engine, "directive_execution")
    r = _approve_rest(client, aid, cookies={"kompany_dashboard_session": session})
    assert r.status_code == 200, r.text
    assert engine.approvals.get(aid).resolved_by == "dashboard"


def test_token_callers_can_still_reject(engine, client):
    aid = file_card(engine, "directive_execution")
    r = client.post(f"/approvals/{aid}/reject", json={"reason": "not now"}, headers=BEARER)
    assert r.status_code == 200, r.text
    assert engine.approvals.get(aid).resolved_by == "api"


def test_token_callers_cannot_approve_through_remote_commands(engine, client):
    engine.settings.telegram_allowed_chat_ids = "1001"
    aid = file_card(engine, "directive_execution")
    r = client.post("/remote/command", json={"source": "telegram", "chat_id": "1001", "text": f"approve {aid}"}, headers=BEARER)
    assert r.status_code == 200
    assert r.json()["status"] == "denied"
    assert status(engine, aid) == "pending"
    assert refused_for(engine, aid)[0]["entrance"] == "api"


# --- GO and policies over HTTP ---------------------------------------------


@pytest.fixture
def dispatched(monkeypatch):
    calls: list[str] = []

    def fake_dispatch(self, session_id, raw_input, classification):
        calls.append(session_id)
        self.channel.update_session_state(session_id, SessionStatus.DISPATCHED)
        return DirectiveResult(
            directive=Directive(raw_input=raw_input), status="completed", message="done",
            session_id=session_id, agents_used=[], total_ai_cost=0.0,
        )

    monkeypatch.setattr(KompanyEngine, "_dispatch_gated", fake_dispatch)
    return calls


def _gated(engine):
    from kompany.agents.ceo import DirectiveClassification

    session = engine.channel.create_session()
    engine.channel.update_session_state(session.id, SessionStatus.GATED)
    engine._stash_gated_directive(session.id, Directive(raw_input="publish"), DirectiveClassification(
        directive_type="operational", reasoning="example", primary_squad="strategy",
        approval_tier="master", estimated_cost_eur=0.0, route="execute",
    ))
    return session.id


def test_go_over_http_needs_the_cookie(engine, client, dispatched):
    sid = _gated(engine)
    r = client.post(f"/channel/sessions/{sid}/go", headers=BEARER)
    assert r.json()["status"] == "refused"
    r = client.post("/channel/send", json={"text": "go", "session_id": sid}, headers=BEARER)
    assert r.json()["status"] == "refused"
    r = client.post("/directive", json={"text": "go", "session_id": sid}, params={"token": TOKEN})
    assert r.json()["status"] == "refused"
    assert dispatched == []
    client.cookies.set("kompany_dashboard_session", _cookie()["kompany_dashboard_session"])
    r = client.post(f"/channel/sessions/{sid}/go")
    assert r.json()["status"] == "completed"
    assert dispatched == [sid]


def test_policy_loosening_over_http_needs_the_cookie(engine, client):
    body = {"agent_role": "cmo", "tool_name": "email.send", "allowed": True, "requires_approval": False}
    r = client.post("/tools/policies", json=body, headers=BEARER)
    assert r.status_code == 403
    assert engine.tool_authorization.get("cmo", "email.send") is None
    assert any(d.get("entrance") == "api" for d in audit_rows(engine, "approval.refused"))
    client.cookies.set("kompany_dashboard_session", _cookie()["kompany_dashboard_session"])
    r = client.post("/tools/policies", json=body)
    assert r.status_code == 200, r.text
    assert engine.tool_authorization.get("cmo", "email.send").allowed is True

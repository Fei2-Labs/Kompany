"""Installs without a dashboard token: what a local browser may approve.

Without a token there is no login. A request counts as a local browser only
when it comes from a loopback address without forwarding headers, names this
machine in its one Host header and carries one Origin equal to the engine's
own address (or the desktop app's fixed origin). It may then approve a short,
closed list of card types; the record says "approved locally without login",
never the founder. Everything else needs a login, and the refusal says how to
set one up. A program on the same machine can send the same request, so this
is a record, not a barrier.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kompany.core.approval_identity import LOCAL_APPROVABLE, LOGIN_STEPS
from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from tests.approval_cards import CARD_TYPES, file_card, refused_for, status

BASE = "http://127.0.0.1:8000"
LOCAL = {"Origin": BASE}
TOKEN = "example-dashboard-token-0123456789abcdef"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.web_dashboard_token = ""
    monkeypatch.setattr(api, "_engine", e)
    return e


@pytest.fixture
def client(engine):
    """A browser on this machine: loopback client address, local host name."""
    return TestClient(api.app, base_url=BASE, client=("127.0.0.1", 51000))


def _approve(client, aid, headers=None):
    return client.post(f"/approvals/{aid}/approve", json={}, headers=headers if headers is not None else LOCAL)


# --- what a local browser may approve ---------------------------------------


@pytest.mark.parametrize("kind", ["system_alert", "glossary_review", "directive_execution",
                                  "delivery_approval", "override"])
def test_listed_types_are_approved_and_recorded_as_local(engine, client, kind):
    aid = file_card(engine, kind)
    r = _approve(client, aid)
    assert r.status_code == 200, r.text
    assert engine.approvals.get(aid).resolved_by == "dashboard-local"
    label = engine.get_approval(aid)["resolved_by_label"]
    assert label.startswith("approved locally without login")
    assert "cannot show who approved" in label
    assert "founder" not in label


def test_listed_types_start_nothing(engine, client, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(KompanyEngine, "execute_decision_packet", lambda *a, **k: calls.append("execute"))
    monkeypatch.setattr(KompanyEngine, "release_delivery", lambda *a, **k: calls.append("release"))
    before = engine.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"]
    for kind in ("system_alert", "directive_execution", "delivery_approval", "override"):
        assert _approve(client, file_card(engine, kind)).status_code == 200
    assert calls == []
    assert engine.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"] == before
    assert engine.projects.list_all() == []


def test_every_other_type_is_refused_with_the_login_steps(engine, client):
    for kind in CARD_TYPES:
        if kind in LOCAL_APPROVABLE:
            continue
        aid = file_card(engine, kind)
        r = _approve(client, aid)
        assert r.status_code == 403, kind
        assert "web_dashboard_token" in r.json()["detail"], kind
        assert status(engine, aid) == "pending", kind
        assert refused_for(engine, aid)[0]["entrance"] == "dashboard-local", kind


@pytest.mark.parametrize("kind", ["target_feasibility", "paid_expense", "channel_post", "outward_action",
                                  "decision_chain_execution", "example_unknown_type", "campaign_plan"])
def test_paying_publishing_unknown_and_plugin_types_are_refused(engine, client, kind):
    aid = file_card(engine, kind)
    assert _approve(client, aid).status_code == 403
    assert status(engine, aid) == "pending"


def test_a_type_with_a_plugin_handler_is_refused(engine, client):
    engine.register_approval_effect("override", on_approve=lambda eng, req: {"status": "example"})
    aid = file_card(engine, "override")
    assert _approve(client, aid).status_code == 403
    assert status(engine, aid) == "pending"


def test_project_create_only_without_budget(engine, client):
    from kompany.state.models import ApprovalRequest

    def card(budget):
        return engine.approvals.create(ApprovalRequest(
            action_type="project_create", summary="Example project",
            payload={"name": f"Example {budget}", "type": "revenue", "budget": budget},
            requested_by="ceo",
        )).id

    free = card(0)
    assert _approve(client, free).status_code == 200
    funded = card(5.0)
    assert _approve(client, funded).status_code == 403
    assert status(engine, funded) == "pending"


def test_execute_steps_need_a_login(engine, client):
    from kompany.core.approval_identity import Actor

    for kind, path in (("decision_chain_execution", "/decision-packet/execute"),
                       ("delivery_approval", "/delivery/release")):
        aid = file_card(engine, kind)
        engine.approve_request(aid, actor=Actor("dashboard"))
        r = client.post(path, json={"approval_id": aid}, headers=LOCAL)
        assert r.status_code == 403, path
        assert refused_for(engine, aid)[-1]["action"] == "execute_approved"


def test_go_and_policy_loosening_need_a_login(engine, client):
    r = client.post("/tools/policies", json={"agent_role": "cmo", "tool_name": "email.send", "allowed": True},
                    headers=LOCAL)
    assert r.status_code == 403
    assert engine.tool_authorization.get("cmo", "email.send") is None


# --- who counts as a local browser ------------------------------------------


def test_desktop_app_origin_still_approves(engine, client):
    aid = file_card(engine, "system_alert")
    assert _approve(client, aid, {"Origin": "tauri://localhost"}).status_code == 200


def test_non_browser_writing_its_own_origin_is_only_recorded(engine, client):
    # A local program can copy what a browser sends; it is recorded as local,
    # which is why this is a record and not proof.
    aid = file_card(engine, "system_alert")
    assert _approve(client, aid, {"Origin": BASE, "User-Agent": "example-script"}).status_code == 200
    assert engine.approvals.get(aid).resolved_by == "dashboard-local"


@pytest.mark.parametrize("headers", [
    {},  # no Origin at all
    {"Origin": "http://127.0.0.1:9999"},  # a page on another local port
    {"Origin": "http://localhost:8000"},  # localhost and 127.0.0.1 mixed
    {"Origin": "https://example.com"},  # an outside site
    {"Origin": BASE, "X-Forwarded-For": "203.0.113.5"},
    {"Origin": BASE, "Forwarded": "for=203.0.113.5"},
    {"Origin": BASE, "X-Real-IP": "203.0.113.5"},
    {"Origin": BASE, "Via": "1.1 example-proxy"},
])
def test_requests_that_are_not_a_local_browser_cannot_approve(engine, client, headers):
    aid = file_card(engine, "system_alert")
    r = _approve(client, aid, headers)
    assert r.status_code in (403, 421), headers
    assert status(engine, aid) == "pending"


def test_outside_name_pointed_at_this_machine_is_refused(engine):
    # A site that points its own name at 127.0.0.1 sends that name as Host.
    c = TestClient(api.app, base_url="http://rebind.example.com:8000", client=("127.0.0.1", 51000))
    aid = file_card(engine, "system_alert")
    r = c.post(f"/approvals/{aid}/approve", json={}, headers={"Origin": "http://rebind.example.com:8000"})
    assert r.status_code == 421
    assert status(engine, aid) == "pending"


def test_another_machine_cannot_approve(engine):
    c = TestClient(api.app, base_url=BASE, client=("192.0.2.10", 51000))
    aid = file_card(engine, "system_alert")
    assert c.post(f"/approvals/{aid}/approve", json={}, headers=LOCAL).status_code == 403
    assert status(engine, aid) == "pending"


def test_cors_origins_do_not_count(engine, client, monkeypatch):
    monkeypatch.setenv("KOMPANY_CORS_ORIGINS", "https://app.example.com")
    aid = file_card(engine, "system_alert")
    assert _approve(client, aid, {"Origin": "https://app.example.com"}).status_code == 403
    assert status(engine, aid) == "pending"


def test_unreadable_settings_count_as_no_approval(engine, client, monkeypatch):
    from kompany.interfaces import api_guard

    monkeypatch.setattr(api_guard, "_settings", lambda: None)
    aid = file_card(engine, "system_alert")
    assert _approve(client, aid).status_code == 403
    assert status(engine, aid) == "pending"


# --- tokens ---------------------------------------------------------------


def test_after_a_token_is_set_only_the_cookie_counts(engine, client):
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    aid = file_card(engine, "system_alert")
    engine.settings.web_dashboard_token = TOKEN
    assert _approve(client, aid).status_code == 401
    r = _approve(client, aid, {**LOCAL, "Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 403
    assert status(engine, aid) == "pending"
    client.cookies.set("kompany_dashboard_session", _dashboard_session_value(TOKEN))
    assert _approve(client, aid).status_code == 200
    assert engine.approvals.get(aid).resolved_by == "dashboard"


def test_a_token_that_disappears_does_not_bring_local_approval_back(engine, client, caplog):
    engine.settings.web_dashboard_token = TOKEN
    client.get("/inbox", headers={"Authorization": f"Bearer {TOKEN}"})
    engine.settings.web_dashboard_token = ""
    aid = file_card(engine, "system_alert")
    r = _approve(client, aid)
    assert r.status_code == 403
    assert "was set on this engine before" in r.json()["detail"]
    assert status(engine, aid) == "pending"
    assert any("token was set on this engine before" in m for m in caplog.messages)


def test_a_token_seen_at_start_counts_as_set_before(engine, client, monkeypatch):
    monkeypatch.setenv("WEB_DASHBOARD_TOKEN", TOKEN)
    KompanyEngine()  # an engine started with the token remembers it
    aid = file_card(engine, "system_alert")
    assert _approve(client, aid).status_code == 403


# --- blocked cards say why ------------------------------------------------


def test_blocked_cards_say_why_in_the_inbox_and_the_card(engine, client):
    blocked = file_card(engine, "tool_action")
    allowed = file_card(engine, "system_alert")
    rows = {r["id"]: r for r in client.get("/inbox").json()}
    assert LOGIN_STEPS in rows[blocked]["approval_blocked"]
    assert rows[allowed]["approval_blocked"] is None
    assert LOGIN_STEPS in client.get(f"/approvals/{blocked}").json()["approval_blocked"]


def test_a_waiting_workflow_says_why_it_waits(engine):
    from kompany.state.models import ApprovalRequest

    card = engine.approvals.create(ApprovalRequest(
        action_type="workflow_step", summary="Example step", payload={"workflow_id": "example"},
        requested_by="ceo",
    ))
    assert LOGIN_STEPS in engine.approval_blocked_reason(card)
    engine.settings.web_dashboard_token = TOKEN
    assert engine.approval_blocked_reason(card) is None

"""Who may start an approved packet and who may release a delivery.

Only the dashboard login, or the command line with --as and the founder's
words for this start or release naming the card, may do it. Token callers
(also with a cookie), the SDK, MCP, Telegram, the automatic approvers and a
local browser without login are refused; a refusal leaves the card as it was
and writes approval.refused. Words given for the approval do not count.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.core.approval_identity import Actor, ApprovalRefused
from kompany.interfaces import api
from kompany.interfaces.cli import app
from tests.approval_cards import audit_rows
from tests.test_engine import _approve_packet, _wire_packet_execution, engine  # noqa: F401

TOKEN = "example-dashboard-token-0123456789abcdef"
FOUNDER = Actor("dashboard")
runner = CliRunner()


@pytest.fixture
def ready(engine, monkeypatch):  # noqa: F811
    engine.initialize_company(name="Example Co", goal="Example goal", capital=50.0)
    _wire_packet_execution(engine)
    engine.settings.web_dashboard_token = TOKEN
    monkeypatch.setattr(api, "_engine", engine)
    return engine


def _packet(engine):
    aid, _ = _approve_packet(engine)
    return aid


def _delivery(engine):
    report = engine.execute_decision_packet(_packet(engine), actor=FOUNDER)
    delivery = report["delivery_approval_id"]
    engine.approve_request(delivery, actor=FOUNDER)
    return delivery


def _cookie():
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    return {"kompany_dashboard_session": _dashboard_session_value(TOKEN)}


def _client(cookies=None, client_addr=("127.0.0.1", 51000)):
    c = TestClient(api.app, base_url="http://127.0.0.1:8000", client=client_addr)
    for k, v in (cookies or {}).items():
        c.cookies.set(k, v)
    return c


def _unchanged(engine, aid, key):
    payload = engine.approvals.get(aid).payload
    assert key not in payload, payload
    rows = [d for d in audit_rows(engine, "approval.refused") if d.get("approval_id") == aid]
    assert rows and rows[-1]["action"] == "execute_approved"


START = ("/decision-packet/execute", "execution_claimed_at")
RELEASE = ("/delivery/release", "release_claimed_at")


def _card_for(engine, what):
    return _packet(engine) if what is START else _delivery(engine)


# --- dashboard login ---------------------------------------------------------


@pytest.mark.parametrize("what", [START, RELEASE], ids=["start", "release"])
def test_dashboard_login_may(ready, what):
    aid = _card_for(ready, what)
    r = _client(_cookie()).post(what[0], json={"approval_id": aid})
    assert r.status_code == 200, r.text
    started = ready.approvals.get(aid).payload
    assert started[what[1]]
    key = "execution_started_by" if what is START else "release_started_by"
    assert started[key]["entrance"] == "dashboard"


# --- token callers -------------------------------------------------------------


@pytest.mark.parametrize("what", [START, RELEASE], ids=["start", "release"])
@pytest.mark.parametrize("how", ["bearer", "query", "bearer-with-cookie"])
def test_token_callers_are_refused(ready, what, how):
    aid = _card_for(ready, what)
    if how == "bearer":
        r = _client().post(what[0], json={"approval_id": aid}, headers={"Authorization": f"Bearer {TOKEN}"})
    elif how == "query":
        r = _client().post(what[0], json={"approval_id": aid}, params={"token": TOKEN})
    else:
        r = _client(_cookie()).post(what[0], json={"approval_id": aid}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 403, r.text
    _unchanged(ready, aid, what[1])


@pytest.mark.parametrize("what", [START, RELEASE], ids=["start", "release"])
def test_after_a_refusal_the_dashboard_still_may(ready, what):
    aid = _card_for(ready, what)
    assert _client().post(what[0], json={"approval_id": aid},
                          headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 403
    assert _client(_cookie()).post(what[0], json={"approval_id": aid}).status_code == 200


# --- local browser without login ------------------------------------------------


@pytest.mark.parametrize("what", [START, RELEASE], ids=["start", "release"])
def test_local_browser_without_login_is_refused(ready, what):
    aid = _card_for(ready, what)
    ready.settings.web_dashboard_token = ""
    ready.db.execute("DELETE FROM company_config WHERE key = 'dashboard_token_seen'")
    ready.db.commit()
    ready._token_seen_cached = False
    r = _client().post(what[0], json={"approval_id": aid}, headers={"Origin": "http://127.0.0.1:8000"})
    assert r.status_code == 403, r.text
    _unchanged(ready, aid, what[1])


# --- other entrances, engine level --------------------------------------------


def _run(engine, what, aid, actor):
    if what is START:
        return engine.execute_decision_packet(aid, actor=actor)
    return engine.release_delivery(aid, actor=actor)


@pytest.mark.parametrize("what", [START, RELEASE], ids=["start", "release"])
@pytest.mark.parametrize("actor", [
    Actor("sdk"), Actor("mcp"), Actor("telegram", chat_id="123"),
    Actor("auto_approve_policy"), Actor("system"), Actor("api"), Actor("cli"),
], ids=["sdk", "mcp", "telegram", "auto", "system", "api", "plain-cli"])
def test_other_entrances_are_refused(ready, what, actor):
    aid = _card_for(ready, what)
    with pytest.raises(ApprovalRefused):
        _run(ready, what, aid, actor)
    _unchanged(ready, aid, what[1])


def test_sdk_methods_are_refused(ready):
    from kompany.interfaces.sdk import Kompany

    aid = _packet(ready)
    with pytest.raises(ApprovalRefused):
        Kompany().execute_decision_packet(aid)
    _unchanged(ready, aid, "execution_claimed_at")


# --- command line -------------------------------------------------------------


def _words(tmp_path, text, name="words.txt"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


CLI = {START: "execute-packet", RELEASE: "release-delivery"}


@pytest.mark.parametrize("what", [START, RELEASE], ids=["start", "release"])
def test_command_line_with_role_and_words_naming_the_card_may(ready, tmp_path, what, monkeypatch):
    from kompany.core.engine import KompanyEngine

    aid = _card_for(ready, what)
    # The command line opens its own engine; the run itself is not under test.
    monkeypatch.setattr(KompanyEngine, "_run_claimed_packet",
                        lambda self, a, r, p: {"status": "awaiting_delivery_approval", "project_id": "p-example",
                                               "delivery_approval_id": None, "tasks_completed": 0,
                                               "tasks_failed": 0, "reviews": []})
    words = _words(tmp_path, f"Yes, go ahead with {aid}. (made-up)")
    result = runner.invoke(app, [CLI[what], aid, "--as", "coo", "--owner-words-file", words])
    assert result.exit_code == 0, result.output
    key = "execution_started_by" if what is START else "release_started_by"
    started = ready.approvals.get(aid).payload[key]
    assert started["by"] == "coo" and aid in started["owner_words"]


@pytest.mark.parametrize("what", [START, RELEASE], ids=["start", "release"])
def test_command_line_without_role_is_refused_with_the_hint(ready, what):
    aid = _card_for(ready, what)
    result = runner.invoke(app, [CLI[what], aid])
    assert result.exit_code != 0
    assert "--as" in result.output
    _unchanged(ready, aid, what[1])


@pytest.mark.parametrize("what", [START, RELEASE], ids=["start", "release"])
def test_command_line_words_must_name_the_card(ready, tmp_path, what):
    aid = _card_for(ready, what)
    words = _words(tmp_path, "Yes, go ahead. (made-up)")
    result = runner.invoke(app, [CLI[what], aid, "--as", "coo", "--owner-words-file", words])
    assert result.exit_code != 0
    _unchanged(ready, aid, what[1])


def test_words_given_for_the_approval_do_not_count_for_the_start(ready, tmp_path):
    from kompany.state.models import ApprovalRequest

    packet = ready.prepare_decision_packet("Example packet", target_amount=100.0)
    aid = packet["approval_id"]
    text = f"Approve and start {aid}. (made-up)"
    ready.approve_request(aid, actor=Actor("cli", delegate="cfo", owner_words=text))
    result = runner.invoke(app, [CLI[START], aid, "--as", "cfo", "--owner-words-file", _words(tmp_path, text)])
    assert result.exit_code != 0
    _unchanged(ready, aid, "execution_claimed_at")
    del ApprovalRequest


def test_the_board_lists_what_waits_to_start_or_release(ready):
    aid = _packet(ready)
    c = _client(_cookie())
    rows = {r["id"]: r for r in c.get("/approvals/ready-to-run").json()}
    assert rows[aid]["run"] == "start"
    assert c.post("/decision-packet/execute", json={"approval_id": aid}).status_code == 200
    rows = {r["id"]: r for r in c.get("/approvals/ready-to-run").json()}
    assert aid not in rows
    delivery = ready.approvals.get(aid).payload["execution_outcome"]["delivery_approval_id"]
    ready.approve_request(delivery, actor=FOUNDER)
    assert {r["id"]: r for r in c.get("/approvals/ready-to-run").json()}[delivery]["run"] == "release"

"""An approval that books nothing says so at every entrance, ends in an
error, and leaves the card in the inbox with the reason (#210, #185).
Invented data only."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.state.models import LedgerCategory as C
from kompany.state.models import Project, ProjectType

TOKEN = "example-dashboard-token-0123456789abcdef"
OWNER = Actor("dashboard")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 100.0)
    e.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    e.settings.web_dashboard_token = TOKEN
    monkeypatch.setattr(api, "_engine", e)
    monkeypatch.setattr("kompany.interfaces.cli_parts.approvals._get_engine",
                        lambda config=None: e)
    return e


def _reversal(e):
    """A reversal card whose row is used up before it is approved."""
    from kompany.core.ledger_reversal import request_ledger_reversal

    e.ledger.record(amount=-30.0, description="estimate", category=C.EXPENSE)
    lid = e.db.execute("SELECT MAX(id) AS id FROM ledger").fetchone()["id"]
    aid = request_ledger_reversal(e, lid, None, "wrong", [])["approval_id"]
    e.ledger.book_reversal(lid, 30.0, "reversal:other", "x", "founder")
    return aid, "nothing left to reverse"


def _repayment(e):
    """A repayment card for a debt that is gone before it is approved."""
    from kompany.core.founder_repayment import request_founder_repayment

    e.ledger.record(amount=30.0, description="advance", category=C.FOUNDER_ADVANCE)
    aid = request_founder_repayment(e, 30.0, "T-1")["approval_id"]
    e.ledger.record(amount=-10.0, description="repaid", category=C.FOUNDER_ADVANCE)
    return aid, "more than the 20.00 still owed"


def _receipt(e):
    """A receipt that another row takes before its card is approved."""
    aid = e.request_paid_expense("p1", 5.0, "tools", "inv-1")["approval_id"]
    e.ledger.record(amount=-5.0, description="tools", category=C.EXPENSE,
                    external_id="paid:inv-1", project_id="p1")
    return aid, "already on the ledger as row"


CARDS = pytest.mark.parametrize("card", [_reversal, _repayment, _receipt])


def _rows(e):
    return e.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"]


def _still_waits(e, aid, why, rows):
    assert _rows(e) == rows
    assert aid in [c["id"] for c in e.inbox()]
    card = e.approvals.get(aid)
    assert card.status.value == "pending" and card.resolved_by is None
    assert "approval_identity" not in card.payload
    thread = " ".join(json.dumps(e.get_approval(aid), default=str).split())
    assert "Nothing was booked" in thread and why in thread


@pytest.fixture
def words(tmp_path):
    path = tmp_path / "owner-words.txt"
    path.write_text("Yes. (made-up text)", encoding="utf-8")
    return ["--as", "cfo", "--owner-words-file", str(path)]


@CARDS
@pytest.mark.parametrize("command", [["approve"], ["approval", "approve"]])
@pytest.mark.parametrize("as_json", [False, True])
def test_command_line(engine, words, card, command, as_json):
    from kompany.interfaces import cli

    aid, why = card(engine)
    rows = _rows(engine)
    r = CliRunner().invoke(cli.app, [*command, aid, *words, *(["--json"] if as_json else [])])
    assert r.exit_code == 1
    out = " ".join(r.output.split())
    assert "Nothing was booked" in out and why in out and "Approved" not in out
    _still_waits(engine, aid, why, rows)


@CARDS
@pytest.mark.parametrize("route", ["rest", "web page"])
def test_dashboard(engine, card, route):
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_value

    client = TestClient(api.app, base_url="http://127.0.0.1:8000")
    client.cookies.set("kompany_dashboard_session", _dashboard_session_value(TOKEN))
    aid, why = card(engine)
    rows = _rows(engine)
    if route == "rest":
        r = client.post(f"/approvals/{aid}/approve", json={})
    else:
        r = client.post("/dashboard/action", json={"action": "approve", "approval_id": aid})
    assert r.status_code == 409
    assert "Nothing was booked" in r.json()["detail"] and why in r.json()["detail"]
    _still_waits(engine, aid, why, rows)


@CARDS
def test_remote_command(engine, card):
    aid, why = card(engine)
    rows = _rows(engine)
    out = engine._execute_remote_command("mobile", "approve", [aid], OWNER)
    assert out["status"] == "failed"
    assert "Nothing was booked" in out["message"] and why in out["message"]
    _still_waits(engine, aid, why, rows)


@CARDS
def test_mcp_and_sdk_cannot_approve_at_all(engine, card):
    from kompany.core.approval_identity import ApprovalRefused
    from kompany.interfaces.mcp_dispatch import dispatch_tool

    aid, _ = card(engine)
    rows = _rows(engine)
    for tool in ("kompany_approve", "kompany_approval_approve"):
        assert "error" in dispatch_tool(engine, tool, {"approval_id": aid})
    with pytest.raises(ApprovalRefused):
        engine.approve_request(aid, actor=Actor("sdk"))
    assert _rows(engine) == rows
    assert engine.approvals.get(aid).status.value == "pending"


def test_nothing_retries_by_itself_and_the_founder_can(engine):
    aid, _ = _repayment(engine)
    engine.approve_request(aid, actor=OWNER)
    engine.ledger.record(amount=10.0, description="advance", category=C.FOUNDER_ADVANCE)
    rows = _rows(engine)
    engine.heartbeat_once()
    assert _rows(engine) == rows
    out = engine.approve_request(aid, actor=OWNER)
    assert out["effect"]["status"] == "booked" and "nothing_booked" not in out["effect"]
    assert engine.approvals.get(aid).status.value == "approved"


def test_the_web_page_reads_the_answer_it_got():
    """The page once read its own request as the answer, before it existed."""
    from pathlib import Path

    from kompany.interfaces import web

    text = Path(web.__file__).read_text(encoding="utf-8")
    assert "answer.detail" in text
    assert "const payload = await response.json()" not in text.split("runDashboardAction", 1)[1]

"""Expenses that are already paid can always be booked (#183)."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from kompany.core.engine import KompanyEngine
from kompany.interfaces.mcp_dispatch import dispatch_tool
from kompany.state.models import LedgerCategory, Project, ProjectType
from kompany.core.approval_identity import Actor


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Co", 50.0)
    e.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    e.fund_project("p1", 10.0)
    return e


def _rows(e):
    return e.db.execute("SELECT * FROM ledger ORDER BY id").fetchall()


def _audit(e, event):
    return e.db.execute(
        "SELECT 1 FROM audit_log WHERE event_type = ?", (event,)
    ).fetchall()


def _file(e, amount=80.0, receipt="r1", **kw):
    return e.request_paid_expense("p1", amount, "tools", receipt, **kw)["approval_id"]


def test_request_books_nothing_and_shows_the_overdraw(engine):
    res = engine.request_paid_expense("p1", 80.0, "tools", "r1")
    assert res["status"] == "pending_approval"
    assert (res["envelope_after"], res["balance_after"]) == (-70.0, -30.0)
    assert len(_rows(engine)) == 1
    assert len(_audit(engine, "ledger.paid_expense_requested")) == 1


def test_company_paid_passes_envelope_and_balance(engine):
    out = engine.approve_request(_file(engine, occurred_at="2026-01-02T10:00:00+01:00"), actor=Actor("dashboard"))
    assert out["effect"]["status"] == "booked"
    assert engine.ledger.get_balance() == pytest.approx(-30.0)
    assert engine.project_budget("p1")["remaining"] == pytest.approx(-70.0)
    assert engine.ledger.owed_to_founder() == 0.0
    assert _rows(engine)[-1]["timestamp"] == "2026-01-02 09:00:00"
    assert len(_audit(engine, "ledger.paid_expense")) == 1


def test_founder_paid_books_expense_and_debt_but_no_income(engine):
    engine.approve_request(_file(engine, paid_by_founder=True), actor=Actor("dashboard"))
    assert engine.ledger.get_balance() == pytest.approx(50.0)
    assert engine.ledger.owed_to_founder() == pytest.approx(80.0)
    budget = engine.project_budget("p1")
    assert budget["spent"] == pytest.approx(80.0)
    assert budget["funded"] == pytest.approx(10.0)
    assert budget["revenue"] == budget["revenue_net"] == 0.0
    assert engine.ledger.total_sales_revenue() == 0.0
    assert engine.ledger.revenue_in_window() == 0.0
    assert engine.ledger.get_totals()["income"] == pytest.approx(50.0)
    assert len(_audit(engine, "ledger.founder_advance")) == 1


def test_expense_and_debt_land_together_or_not_at_all(engine, monkeypatch):
    aid = _file(engine, paid_by_founder=True)
    record = engine.ledger.record

    def fail_on_debt(*args, **kw):
        if kw["category"] == LedgerCategory.FOUNDER_ADVANCE:
            raise RuntimeError("disk full")
        return record(*args, **kw)

    monkeypatch.setattr(engine.ledger, "record", fail_on_debt)
    with pytest.raises(RuntimeError):
        engine.approve_request(aid, actor=Actor("dashboard"))
    assert len(_rows(engine)) == 1
    monkeypatch.undo()
    # Approving again books it.
    assert engine.approve_request(aid, actor=Actor("dashboard"))["effect"]["status"] == "booked"
    assert len(_rows(engine)) == 3


def test_one_receipt_is_booked_once(engine):
    aid = _file(engine)
    with pytest.raises(ValueError, match="already asks"):
        _file(engine)
    engine.approve_request(aid, actor=Actor("dashboard"))
    engine.approve_request(aid, actor=Actor("dashboard"))
    assert len(_rows(engine)) == 2
    with pytest.raises(ValueError, match="already booked"):
        _file(engine)


@pytest.mark.parametrize("approver", ["auto_approve_policy", "system"])
def test_only_the_founder_can_approve(engine, approver):
    aid = _file(engine)
    from kompany.core.approval_identity import ApprovalRefused

    with pytest.raises(ApprovalRefused):
        engine.approve_request(aid, actor=Actor(approver))
    assert engine.approvals.get(aid).status.value == "pending"
    assert len(_rows(engine)) == 1


@pytest.mark.parametrize(
    "tool", ["kompany_approve", "kompany_approval_approve", "kompany_remote_command"]
)
def test_agents_cannot_approve_through_mcp(engine, tool):
    aid = _file(engine)
    out = dispatch_tool(engine, tool, {"approval_id": aid, "text": f"/approve {aid}"})
    assert "error" in out or out.get("status") == "denied"
    assert engine.approvals.get(aid).status.value == "pending"
    assert len(_rows(engine)) == 1


def test_reject_books_nothing(engine):
    out = engine.reject_request(_file(engine), reason="wrong", actor=Actor("dashboard"))
    assert out["effect"] == {"status": "declined"}
    assert len(_rows(engine)) == 1
    assert len(_audit(engine, "ledger.paid_expense_rejected")) == 1


def test_normal_spending_keeps_the_envelope_limit(engine):
    with pytest.raises(ValueError, match="Envelope overdraw"):
        engine.record_project_expense("p1", 10.01, "too much")
    engine.approve_request(_file(engine, amount=5.0), actor=Actor("dashboard"))
    with pytest.raises(ValueError, match="Envelope overdraw"):
        engine.record_project_expense("p1", 5.01, "too much")


@pytest.mark.parametrize(
    "args,match",
    [
        (("p1", 0.0, "x", "r"), "> 0"),
        (("p1", float("nan"), "x", "r"), "> 0"),
        (("p1", 1.0, " ", "r"), "description"),
        (("p1", 1.0, "x", " "), "receipt"),
        (("nope", 1.0, "x", "r"), "Unknown project"),
        (("p1", 1.0, "x", "r", False, "yesterday"), "ISO 8601"),
    ],
)
def test_invalid_input(engine, args, match):
    with pytest.raises(ValueError, match=match):
        engine.request_paid_expense(*args)
    assert engine.approvals.list_pending() == []


def test_cli_file_approve_and_show_debt(engine, monkeypatch, tmp_path):
    from kompany.interfaces import cli

    for mod in ("projects", "approvals"):
        monkeypatch.setattr(
            f"kompany.interfaces.cli_parts.{mod}._get_engine", lambda config=None: engine
        )
    run = CliRunner().invoke
    r = run(cli.app, ["paid-expense", "p1", "80", "tools", "--receipt", "r1", "--by-founder"])
    assert r.exit_code == 0, r.output
    aid = engine.approvals.list_pending()[-1].id
    assert aid in r.output
    # The command line approves only when it names who acts for the founder.
    words = tmp_path / "owner-words.txt"
    words.write_text("Yes, go ahead. (made-up text)", encoding="utf-8")
    assert run(cli.app, ["approve", aid, "--as", "cfo", "--owner-words-file", str(words)]).exit_code == 0
    assert '"owed_to_founder": 80.0' in run(cli.app, ["budgets", "--json"]).output
    again = run(cli.app, ["paid-expense", "p1", "80", "tools", "--receipt", "r1"])
    assert again.exit_code == 1 and "already booked" in again.output

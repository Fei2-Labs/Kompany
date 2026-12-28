"""Every approval records who really approved it; no identity is assumed.

B4: engine and storage refuse to approve or reject without an identity.
B8: the automatic approvers keep their own card types and nothing else.
B11: the ledger reads the same after the change, and the database schema
does not change, so an older version still opens the file.
"""

from __future__ import annotations

import inspect

import pytest

from kompany.core.engine import KompanyEngine
from kompany.state.approvals import ApprovalRequests
from kompany.state.models import Project, ProjectType
from tests.approval_cards import (
    CARD_TYPES,
    approved_for,
    file_card,
    refused_for,
    status,
)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


def _actor(entrance, **kw):
    from kompany.core.approval_identity import Actor

    return Actor(entrance, **kw)


# --- B4: no identity, no approval ------------------------------------------


def test_engine_approve_without_identity_raises_and_keeps_card_pending(engine):
    aid = file_card(engine, "directive_execution")
    with pytest.raises(TypeError):
        engine.approve_request(aid)
    with pytest.raises(TypeError):
        engine.approve_request(aid, approved_by="master")
    assert status(engine, aid) == "pending"
    assert approved_for(engine, aid) == []


def test_engine_approve_with_a_bare_name_raises(engine):
    aid = file_card(engine, "directive_execution")
    with pytest.raises(TypeError):
        engine.approve_request(aid, actor="master")
    assert status(engine, aid) == "pending"


def test_engine_reject_without_identity_raises(engine):
    aid = file_card(engine, "directive_execution")
    with pytest.raises(TypeError):
        engine.reject_request(aid, reason="no")
    assert status(engine, aid) == "pending"


def test_storage_approve_and_reject_need_an_identity(engine):
    aid = file_card(engine, "directive_execution")
    with pytest.raises(TypeError):
        engine.approvals.approve(aid)
    with pytest.raises(TypeError):
        engine.approvals.reject(aid)
    with pytest.raises(ValueError):
        engine.approvals.approve(aid, approved_by="")
    with pytest.raises(ValueError):
        engine.approvals.reject(aid, rejected_by="  ")
    assert status(engine, aid) == "pending"


def test_no_approval_entry_point_defaults_to_the_founder():
    from kompany.interfaces.sdk_parts import namespaces

    checked = [
        KompanyEngine.approve_request,
        KompanyEngine.reject_request,
        KompanyEngine.execute_decision_packet,
        KompanyEngine.release_delivery,
        KompanyEngine.set_tool_policy,
        ApprovalRequests.approve,
        ApprovalRequests.reject,
    ]
    checked += [
        getattr(cls, name)
        for cls in vars(namespaces).values()
        if inspect.isclass(cls)
        for name in ("approve", "reject")
        if hasattr(cls, name)
    ]
    for fn in checked:
        for param in inspect.signature(fn).parameters.values():
            assert param.default != "master", f"{fn.__qualname__}({param.name}) defaults to the founder"


# --- the record -------------------------------------------------------------


def test_dashboard_approval_records_the_entrance(engine):
    aid = file_card(engine, "directive_execution")
    out = engine.approve_request(aid, actor=_actor("dashboard"))
    assert out["resolved_by"] == "dashboard"
    assert engine.approvals.get(aid).resolved_by == "dashboard"
    assert approved_for(engine, aid)[0]["entrance"] == "dashboard"


def test_rejection_records_the_entrance(engine):
    aid = file_card(engine, "directive_execution")
    engine.reject_request(aid, actor=_actor("mcp"), reason="not now")
    request = engine.approvals.get(aid)
    assert request.status.value == "rejected"
    assert request.resolved_by == "mcp"


def test_an_unknown_entrance_is_not_accepted():
    with pytest.raises(ValueError):
        _actor("master")
    with pytest.raises(ValueError):
        _actor("")


# --- B8: automatic approvers ---------------------------------------------


def test_auto_policy_still_approves_tool_actions(engine):
    aid = file_card(engine, "tool_action")
    out = engine.approve_request(aid, actor=_actor("auto_approve_policy"))
    assert out["status"] == "approved"
    assert engine.approvals.get(aid).resolved_by == "auto_approve_policy"


def test_system_still_resolves_system_alerts(engine):
    aid = file_card(engine, "system_alert")
    out = engine.approve_request(aid, actor=_actor("system"))
    assert out["status"] == "approved"
    assert engine.approvals.get(aid).resolved_by == "system"


@pytest.mark.parametrize("entrance,own", [("auto_approve_policy", "tool_action"), ("system", "system_alert")])
def test_automatic_approvers_cannot_approve_other_cards(engine, entrance, own):
    from kompany.core.approval_identity import ApprovalRefused

    for kind in CARD_TYPES:
        if kind == own:
            continue
        aid = file_card(engine, kind)
        with pytest.raises(ApprovalRefused):
            engine.approve_request(aid, actor=_actor(entrance))
        assert status(engine, aid) == "pending", kind
        assert refused_for(engine, aid)[0]["entrance"] == entrance


# --- B11: ledger and schema -------------------------------------------------


def test_paid_expense_books_the_same_ledger_rows(engine):
    engine.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    engine.fund_project("p1", 10.0)
    aid = engine.request_paid_expense("p1", 80.0, "tools", "r1", paid_by_founder=True)["approval_id"]
    engine.approve_request(aid, actor=_actor("dashboard"))
    assert engine.ledger.get_balance() == pytest.approx(50.0)
    assert engine.ledger.owed_to_founder() == pytest.approx(80.0)
    assert engine.ledger.total_sales_revenue() == 0.0
    assert engine.ledger.get_totals()["income"] == pytest.approx(50.0)
    # Founder capital keeps its ledger marker; the card records the entrance.
    capital = engine.db.execute(
        "SELECT approved_by FROM ledger WHERE category = 'income' ORDER BY id LIMIT 1"
    ).fetchone()
    assert capital["approved_by"] == "master"
    assert engine.approvals.get(aid).resolved_by == "dashboard"


def _schema(db) -> list[tuple]:
    return [
        tuple(r)
        for r in db.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]


def test_old_approvals_stay_as_they_were_and_the_schema_does_not_change(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    first = KompanyEngine()
    first.initialize_company("Example Co", 50.0)
    old = file_card(first, "directive_execution")
    first.db.execute(
        "UPDATE approval_requests SET status = 'approved', resolved_by = 'master', "
        "resolved_at = datetime('now') WHERE id = ?",
        (old,),
    )
    first.db.commit()
    before = _schema(first.db)
    version = first.db.execute("PRAGMA user_version").fetchone()[0]

    again = KompanyEngine()
    aid = file_card(again, "directive_execution")
    again.approve_request(aid, actor=_actor("dashboard"))
    again.reject_request(file_card(again, "directive_execution"), actor=_actor("cli"), reason="no")

    assert _schema(again.db) == before
    assert again.db.execute("PRAGMA user_version").fetchone()[0] == version
    row = again.approvals.get(old)
    assert (row.status.value, row.resolved_by) == ("approved", "master")
    assert again.get_approval(old)["resolved_by"] == "master"


def test_telegram_continues_sessions_but_does_not_approve_cards(engine):
    from kompany.core.approval_identity import ApprovalRefused

    aid = file_card(engine, "directive_execution")
    with pytest.raises(ApprovalRefused):
        engine.approve_request(aid, actor=_actor("telegram", chat_id="1001"))
    assert status(engine, aid) == "pending"

"""Paying the founder back in cash (#185).

The engine does not route the card yet (registration lives in
``core/approval_effects.py``), so approval is exercised the way
``apply_post_approve_effect`` calls it: inside ``db.write_transaction``.
"""

from __future__ import annotations

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from kompany.core.founder_repayment import (
    ACTION_FOUNDER_REPAYMENT,
    approve_founder_repayment,
    reject_founder_repayment,
    request_founder_repayment,
)
from kompany.state.models import LedgerCategory, Project, ProjectType


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Co", 50.0)
    e.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    e.fund_project("p1", 10.0)
    # The founder paid 30 privately: the company owes 30.
    aid = e.request_paid_expense("p1", 30.0, "tools", "r1", paid_by_founder=True)["approval_id"]
    e.approve_request(aid, actor=Actor("dashboard"))
    assert e.ledger.owed_to_founder() == pytest.approx(30.0)
    return e


def _rows(e):
    return e.db.execute("SELECT * FROM ledger ORDER BY id").fetchall()


def _audit(e, event):
    return e.db.execute(
        "SELECT 1 FROM audit_log WHERE event_type = ?", (event,)
    ).fetchall()


def _approve(e, aid):
    with e.db.write_transaction():
        return approve_founder_repayment(e, e.approvals.get(aid))


def _file(e, amount=10.0, reference="t1", **kw):
    return request_founder_repayment(e, amount, reference, **kw)["approval_id"]


def test_request_books_nothing_and_shows_the_result(engine):
    before = len(_rows(engine))
    res = request_founder_repayment(engine, 10.0, "t1")
    assert res["status"] == "pending_approval"
    assert res["owed_after"] == pytest.approx(20.0)
    assert res["balance_after"] == pytest.approx(40.0)
    assert len(_rows(engine)) == before
    card = engine.approvals.get(res["approval_id"])
    assert card.action_type == ACTION_FOUNDER_REPAYMENT
    assert card.project_id is None
    assert len(_audit(engine, "ledger.founder_repayment_requested")) == 1


def test_approve_books_one_negative_advance_row_without_project(engine):
    spent = engine.project_budget("p1")["spent"]
    aid = _file(engine, occurred_at="2026-01-02T10:00:00+01:00")
    out = _approve(engine, aid)
    assert out["status"] == "booked"
    row = _rows(engine)[-1]
    assert row["category"] == LedgerCategory.FOUNDER_ADVANCE.value
    assert row["amount"] == pytest.approx(-10.0)
    assert row["project_id"] is None
    assert row["external_id"] == "repay:t1"
    assert row["approved_by"] == "master"
    assert row["timestamp"] == "2026-01-02 09:00:00"
    assert engine.ledger.get_balance() == pytest.approx(40.0)
    assert engine.ledger.owed_to_founder() == pytest.approx(20.0)
    # Not revenue, not an expense on any envelope.
    assert engine.project_budget("p1")["spent"] == pytest.approx(spent)
    assert engine.ledger.total_sales_revenue() == 0.0
    payload = engine.approvals.get(aid).payload
    assert payload["effect_applied"] is True
    assert payload["ledger_id"] == row["id"]
    assert len(_audit(engine, "ledger.founder_repayment")) == 1


def test_full_repayment_clears_the_debt(engine):
    _approve(engine, _file(engine, amount=30.0))
    assert engine.ledger.owed_to_founder() == pytest.approx(0.0)


@pytest.mark.parametrize("amount", [0, -1, float("nan"), float("inf")])
def test_bad_amount_refused(engine, amount):
    with pytest.raises(ValueError, match="> 0"):
        request_founder_repayment(engine, amount, "t1")


@pytest.mark.parametrize("reference", ["", "   ", "repay:", " Repay:  "])
def test_reference_required(engine, reference):
    with pytest.raises(ValueError, match="reference"):
        request_founder_repayment(engine, 5.0, reference)


def test_bad_date_refused_on_request(engine):
    with pytest.raises(ValueError, match="ISO 8601"):
        request_founder_repayment(engine, 5.0, "t1", occurred_at="yesterday")


def test_more_than_the_debt_refused(engine):
    with pytest.raises(ValueError, match="open debt"):
        request_founder_repayment(engine, 30.01, "t1")


def test_no_debt_no_repayment(engine):
    _approve(engine, _file(engine, amount=30.0))
    with pytest.raises(ValueError, match="open debt"):
        request_founder_repayment(engine, 1.0, "t2")


def test_waiting_cards_count_towards_the_debt(engine):
    _file(engine, amount=20.0, reference="t1")
    with pytest.raises(ValueError, match="open debt"):
        request_founder_repayment(engine, 11.0, "t2")
    _file(engine, amount=10.0, reference="t2")


def test_snoozed_cards_still_count(engine):
    aid = _file(engine, amount=25.0, reference="t1")
    engine.approvals.snooze(aid, 60)
    with pytest.raises(ValueError, match="open debt"):
        request_founder_repayment(engine, 10.0, "t2")
    with pytest.raises(ValueError, match="already asks"):
        request_founder_repayment(engine, 1.0, "T1")


def test_rejected_card_frees_its_share(engine):
    aid = _file(engine, amount=30.0, reference="t1")
    engine.approvals.reject(aid, rejected_by="master", reason="no")
    _file(engine, amount=30.0, reference="t2")


@pytest.mark.parametrize("again", ["t1", "T1", "  t1 ", " T1\t", "repay:t1", "REPAY: t1"])
def test_same_reference_refused_while_waiting(engine, again):
    _file(engine, amount=5.0, reference="t1")
    with pytest.raises(ValueError, match="already asks"):
        request_founder_repayment(engine, 5.0, again)


@pytest.mark.parametrize("again", ["t1", "T1", "  t1 ", "repay:T1"])
def test_same_reference_refused_once_booked(engine, again):
    _approve(engine, _file(engine, amount=5.0, reference="t1"))
    with pytest.raises(ValueError, match="already booked"):
        request_founder_repayment(engine, 5.0, again)


def test_approve_twice_books_once(engine):
    aid = _file(engine)
    assert _approve(engine, aid)["status"] == "booked"
    assert _approve(engine, aid)["status"] == "already_booked"
    repayments = [r for r in _rows(engine) if (r["external_id"] or "").startswith("repay:")]
    assert len(repayments) == 1
    assert engine.ledger.owed_to_founder() == pytest.approx(20.0)


def test_approve_checks_the_reference_again(engine):
    # Two cards slipped past the request check (e.g. filed before this
    # version); the second one must not book.
    a = _file(engine, amount=5.0, reference="t1")
    b = _file(engine, amount=5.0, reference="t2")
    engine.approvals.update_payload(b, {"reference": " T1 "})
    assert _approve(engine, a)["status"] == "booked"
    out = _approve(engine, b)
    assert out["status"] == "already_booked"
    assert not engine.approvals.get(b).payload.get("effect_applied")
    assert engine.ledger.owed_to_founder() == pytest.approx(25.0)


def test_approve_checks_the_debt_again(engine):
    a = _file(engine, amount=20.0, reference="t1")
    b = _file(engine, amount=10.0, reference="t2")
    engine.approvals.update_payload(b, {"amount": 15.0})
    assert _approve(engine, a)["status"] == "booked"
    out = _approve(engine, b)
    assert out["status"] == "exceeds_debt"
    assert not engine.approvals.get(b).payload.get("effect_applied")
    assert engine.ledger.owed_to_founder() == pytest.approx(10.0)


def test_unique_index_does_not_see_rows_without_project(engine):
    # Why the check looks for project_id IS NULL itself: a stray row with
    # the same key and no project is accepted by the database.
    engine.ledger.record(
        amount=-1.0, description="x", category=LedgerCategory.FOUNDER_ADVANCE,
        external_id="repay:t1",
    )
    with pytest.raises(ValueError, match="already booked"):
        request_founder_repayment(engine, 5.0, "t1")


@pytest.mark.parametrize("patch", [{"amount": 0}, {"amount": "x"}, {"reference": "  "}])
def test_invalid_payload_books_nothing(engine, patch):
    aid = _file(engine)
    engine.approvals.update_payload(aid, patch)
    before = len(_rows(engine))
    assert _approve(engine, aid)["status"] == "invalid_payload"
    assert len(_rows(engine)) == before


def test_failure_inside_the_transaction_leaves_nothing(engine, monkeypatch):
    aid = _file(engine)
    before = len(_rows(engine))

    def boom(*a, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(engine.approvals, "update_payload", boom)
    with pytest.raises(RuntimeError):
        _approve(engine, aid)
    assert len(_rows(engine)) == before
    assert engine.ledger.owed_to_founder() == pytest.approx(30.0)


def test_reject_books_nothing(engine):
    aid = _file(engine)
    before = len(_rows(engine))
    assert reject_founder_repayment(engine, engine.approvals.get(aid)) == {"status": "declined"}
    assert len(_rows(engine)) == before
    assert len(_audit(engine, "ledger.founder_repayment_rejected")) == 1

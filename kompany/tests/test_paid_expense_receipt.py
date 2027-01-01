"""Receipt ids lose any leading ``paid:`` and are booked once on any
project, also against the old doubled key (#210). Invented data only."""

from __future__ import annotations

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from kompany.core.paid_expense import normalize_receipt, receipt_keys
from kompany.state.models import LedgerCategory, Project, ProjectType

OWNER = Actor("dashboard")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Co", 50.0)
    e.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    e.projects.create(Project(id="p2", name="Other", type=ProjectType.REVENUE))
    return e


def _file(e, receipt, project="p1"):
    return e.request_paid_expense(project, 5.0, "tools", receipt)


@pytest.mark.parametrize(
    "raw,clean",
    [("inv-1", "inv-1"), (" paid:inv-1 ", "inv-1"), ("paid:paid:inv-1", "inv-1"),
     ("PAID: paid:inv-1", "inv-1"), ("paid:", "")],
)
def test_normalize(raw, clean):
    assert normalize_receipt(raw) == clean


def test_keys_cover_the_old_doubled_prefix():
    assert receipt_keys("paid:inv-1") == ["paid:inv-1", "paid:paid:inv-1"]


def test_new_rows_get_a_single_prefix(engine):
    aid = _file(engine, "paid:paid:inv-1")["approval_id"]
    assert engine.approvals.get(aid).payload["receipt"] == "inv-1"
    engine.approve_request(aid, actor=OWNER)
    assert engine.ledger.find_by_external_id("p1", "paid:inv-1") is not None


def test_prefixed_and_plain_receipt_are_one_receipt(engine):
    engine.approve_request(_file(engine, "inv-1")["approval_id"], actor=OWNER)
    with pytest.raises(ValueError, match="already booked on p1"):
        _file(engine, "paid:inv-1")


def test_booked_on_another_project_is_refused(engine):
    engine.approve_request(_file(engine, "inv-1", "p1")["approval_id"], actor=OWNER)
    with pytest.raises(ValueError, match="already booked"):
        _file(engine, "inv-1", "p2")


def test_old_doubled_key_blocks_a_new_booking(engine):
    engine.ledger.record(amount=-5.0, description="old", category=LedgerCategory.EXPENSE,
                         project_id="p1", external_id="paid:paid:inv-7")
    with pytest.raises(ValueError, match="already booked"):
        _file(engine, "inv-7")


def test_pending_card_is_compared_without_prefix_on_any_project(engine):
    _file(engine, "inv-1", "p1")
    with pytest.raises(ValueError, match="already asks"):
        _file(engine, " paid:inv-1", "p2")


def test_approval_checks_other_projects_and_the_old_key(engine):
    a = _file(engine, "inv-1", "p1")["approval_id"]
    # The receipt lands elsewhere before the card is approved.
    engine.ledger.record(amount=-5.0, description="old", category=LedgerCategory.EXPENSE,
                         project_id="p2", external_id="paid:paid:inv-1")
    out = engine.approve_request(a, actor=OWNER)
    assert out["effect"]["status"] == "already_booked"
    rows = engine.db.execute(
        "SELECT COUNT(*) AS n FROM ledger WHERE external_id LIKE '%inv-1'"
    ).fetchone()["n"]
    assert rows == 1
    # The card booked nothing: it waits again and says so.
    assert "already on the ledger" in out["effect"]["nothing_booked"]
    assert engine.approvals.get(a).status.value == "pending"


# -- the same receipt again, once its booking is reversed to zero -------------


def _reverse(e, ledger_id, amount=None):
    from kompany.core.ledger_reversal import request_ledger_reversal

    aid = request_ledger_reversal(e, ledger_id, amount, "wrong", [])["approval_id"]
    assert e.approve_request(aid, actor=OWNER)["effect"]["status"] == "reversed"


def _book(e, receipt, project="p1", **kw):
    aid = e.request_paid_expense(project, 5.0, "tools", receipt, **kw)["approval_id"]
    return e.approve_request(aid, actor=OWNER)["effect"]


def test_a_receipt_is_free_again_only_at_zero(engine):
    first = _book(engine, "inv-1")["ledger_id"]
    _reverse(engine, first, 4.0)
    with pytest.raises(ValueError, match="already booked"):
        _file(engine, "inv-1")
    _reverse(engine, first)
    res = _file(engine, "paid:inv-1")
    assert f"ledger row {first}" in engine.approvals.get(res["approval_id"]).summary
    second = engine.approve_request(res["approval_id"], actor=OWNER)["effect"]
    assert second["status"] == "booked"
    assert engine.ledger.get_row(second["ledger_id"])["rebooks_id"] == first
    # Booked again means taken again, on every project.
    for project in ("p1", "p2"):
        with pytest.raises(ValueError, match="already booked"):
            _file(engine, "inv-1", project)
    _reverse(engine, second["ledger_id"])
    third = _book(engine, "inv-1", "p2")["ledger_id"]
    assert engine.ledger.get_row(third)["rebooks_id"] == second["ledger_id"]


def test_company_expense_becomes_a_founder_advance(engine):
    first = _book(engine, "inv-1")["ledger_id"]
    assert engine.ledger.get_balance() == pytest.approx(45.0)
    _reverse(engine, first)
    again = _book(engine, "inv-1", paid_by_founder=True)["ledger_id"]
    assert engine.ledger.get_balance() == pytest.approx(50.0)
    assert engine.ledger.owed_to_founder() == pytest.approx(5.0)
    # The new pair is reversed together too.
    _reverse(engine, again)
    assert engine.ledger.owed_to_founder() == pytest.approx(0.0)
    assert engine.ledger.get_balance() == pytest.approx(50.0)


def test_old_doubled_key_is_free_again_at_zero(engine):
    engine.ledger.record(amount=-5.0, description="old", category=LedgerCategory.EXPENSE,
                         project_id="p1", external_id="paid:paid:inv-7")
    old = engine.ledger.find_by_external_id("p1", "paid:paid:inv-7")["id"]
    _reverse(engine, old)
    new = engine.ledger.get_row(_book(engine, "inv-7")["ledger_id"])
    assert new["rebooks_id"] == old


def test_one_row_is_rebooked_once(engine):
    import sqlite3

    first = _book(engine, "inv-1")["ledger_id"]
    for key, fails in (("a", False), ("b", True)):
        kw = dict(amount=-5.0, description="x", category=LedgerCategory.EXPENSE,
                  project_id="p1", external_id=key, rebooks_id=first)
        if fails:
            with pytest.raises(sqlite3.IntegrityError):
                engine.ledger.record(**kw)
        else:
            engine.ledger.record(**kw)


def test_only_whole_cents(engine):
    with pytest.raises(ValueError, match="whole cents"):
        engine.request_paid_expense("p1", 10.004, "tools", "inv-1")


def test_a_fractional_card_filed_before_the_check_is_refused(engine):
    aid = _file(engine, "inv-1")["approval_id"]
    engine.approvals.update_payload(aid, {"amount": 10.004})
    out = engine.approve_request(aid, actor=OWNER)
    assert out["effect"]["status"] == "refused" and out["status"] == "pending"
    assert "whole cents" in out["effect"]["detail"]
    assert engine.ledger.find_by_external_id("p1", "paid:inv-1") is None
    assert engine.ledger.get_balance() == pytest.approx(50.0)


@pytest.mark.parametrize(
    "receipt,old_key",
    [
        ("PAID:inv-1", "paid:PAID:inv-1"),
        ("inv-1", "paid:PAID:inv-1"),
        ("paid: inv-2", "paid:paid: inv-2"),
        (" inv-2 ", "paid:paid: inv-2"),
        ("inv-4", "paid:paid:paid:inv-4"),
        ("Paid:Paid:inv-5", "paid:Paid:Paid:inv-5"),
    ],
)
def test_an_old_receipt_spelling_blocks_a_second_booking(engine, receipt, old_key):
    engine.ledger.record(amount=-5.0, description="old", category=LedgerCategory.EXPENSE,
                         project_id="p1", external_id=old_key)
    with pytest.raises(ValueError, match="already booked"):
        engine.request_paid_expense("p1", 5.0, "tools", receipt)


def test_approval_also_sees_an_old_receipt_spelling(engine):
    aid = _file(engine, "PAID:inv-9")["approval_id"]
    engine.ledger.record(amount=-5.0, description="old", category=LedgerCategory.EXPENSE,
                         project_id="p1", external_id="paid:PAID:inv-9")
    out = engine.approve_request(aid, actor=OWNER)
    assert out["effect"]["status"] == "already_booked"
    assert "already on the ledger" in out["effect"]["nothing_booked"]
    assert engine.db.execute(
        "SELECT COUNT(*) AS n FROM ledger WHERE description = 'tools'"
    ).fetchone()["n"] == 0


def test_a_stale_card_with_a_non_numeric_amount_books_nothing(engine):
    aid = _file(engine, "inv-1")["approval_id"]
    engine.approvals.update_payload(aid, {"amount": "abc"})
    out = engine.approve_request(aid, actor=OWNER)
    assert out["effect"]["status"] == "invalid_payload"
    assert out["status"] == "pending"
    assert "Nothing was booked" in out["effect"]["nothing_booked"]
    assert engine.ledger.find_by_external_id("p1", "paid:inv-1") is None
    assert engine.approvals.get(aid).status.value == "pending"
    assert engine.db.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE event_type = 'approval_effect.nothing_booked'"
    ).fetchone()["n"] == 1


def test_two_concurrent_requests_for_one_receipt_file_one_card(engine, monkeypatch):
    import threading

    barrier = threading.Barrier(2)
    first_in = threading.Event()
    release = threading.Event()
    create = engine.approvals.create

    def slow_create(*args, **kw):
        # Hold the first card's insert open so a second request would pass
        # the checks too if the check and the card were not one transaction.
        if not first_in.is_set():
            first_in.set()
            release.wait(0.3)
        else:
            release.set()
        return create(*args, **kw)

    monkeypatch.setattr(engine.approvals, "create", slow_create)
    results, errors = [], []

    def go(project, receipt):
        barrier.wait()
        try:
            results.append(engine.request_paid_expense(project, 5.0, "tools", receipt))
        except ValueError as exc:
            errors.append(str(exc))

    threads = [
        threading.Thread(target=go, args=("p1", "inv-1")),
        threading.Thread(target=go, args=("p2", " paid:inv-1 ")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 1 and len(errors) == 1
    assert "already asks to book" in errors[0]
    assert len(engine.approvals.list_pending()) == 1

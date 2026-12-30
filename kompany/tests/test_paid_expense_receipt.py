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
    assert engine.approvals.get(a).payload["effect_applied"] is True

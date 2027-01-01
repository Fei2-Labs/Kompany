"""kompany merge keeps reversals and rebookings on their own rows (#210).
Invented data in throw-away folders only."""

from __future__ import annotations

import json

import pytest

from kompany.state.database import Database
from kompany.state.ledger import Ledger
from kompany.state.merge_company import MergeRefused, merge_company
from kompany.state.models import LedgerCategory as C


def _side(path):
    db = Database(path)
    db.execute("INSERT OR REPLACE INTO company_config(key, value) VALUES ('company_name', 'Acme')")
    _row(db, 100.0, "seed", "2031-01-01 09:00:00", category=C.INCOME)
    return db


def _row(db, amount, description, ts, category=C.EXPENSE, **kw):
    Ledger(db).record(amount=amount, description=description, category=category,
                      timestamp=ts, **kw)
    return db.execute("SELECT MAX(id) AS id FROM ledger").fetchone()["id"]


def _undo(db, ledger_id, amount, card):
    return Ledger(db).book_reversal(ledger_id, amount, f"reversal:{card}", "undo", "founder")[0]["id"]


def _by_text(db, text):
    return dict(db.execute("SELECT * FROM ledger WHERE description = ?", (text,)).fetchone())


@pytest.fixture
def sides(tmp_path):
    local, other = _side(tmp_path / "local"), _side(tmp_path / "other")
    # The same id is a different row on each side.
    assert _row(local, -5.0, "local spend", "2031-01-02 09:00:00") == 2
    yield local, other, tmp_path / "other" / "kompany.db"
    local.close()


def _merge(sides, **kw):
    sides[1].commit()
    sides[1].close()
    return merge_company(sides[0], sides[2], **kw)


def test_reversal_follows_its_row(sides):
    local, other, _ = sides
    lid = _row(other, -30.0, "server spend", "2031-01-03 09:00:00")
    _undo(other, lid, 10.0, "a")
    _undo(other, lid, 20.0, "b")
    report = _merge(sides)
    assert report.inserted["ledger"] == 3
    ledger, target = Ledger(local), _by_text(local, "server spend")
    assert ledger.reversed_total(target["id"]) == pytest.approx(30.0)
    assert ledger.reversed_total(_by_text(local, "local spend")["id"]) == 0.0
    assert ledger.get_totals()["expense"] == pytest.approx(-5.0)


def test_merging_twice_adds_nothing(sides, tmp_path):
    local, other, path = sides
    _undo(other, _row(other, -30.0, "server spend", "2031-01-03 09:00:00"), 10.0, "a")
    _merge(sides)
    assert "ledger" not in merge_company(local, path).inserted


def test_two_equal_rows_keep_their_own_reversals(sides):
    local, other, _ = sides
    first = _row(other, -30.0, "twin", "2031-01-03 09:00:00")
    second = _row(other, -30.0, "twin", "2031-01-03 09:00:00")
    _undo(other, first, 30.0, "a")
    _undo(other, second, 7.0, "b")
    _merge(sides)
    ids = [r["id"] for r in local.execute("SELECT id FROM ledger WHERE description = 'twin' ORDER BY id")
           .fetchall()]
    assert [Ledger(local).reversed_total(i) for i in ids] == [30.0, 7.0]


def test_rebooked_receipt_and_its_reversal_follow(sides):
    local, other, _ = sides
    first = _row(other, -30.0, "first", "2031-01-03 09:00:00", external_id="paid:x", project_id="p")
    _undo(other, first, 30.0, "a")
    again = _row(other, -30.0, "again", "2031-01-04 09:00:00", external_id="paid:x:rebook:c",
                 project_id="p", rebooks_id=first)
    _undo(other, again, 4.0, "b")
    _merge(sides)
    assert _by_text(local, "again")["rebooks_id"] == _by_text(local, "first")["id"]
    assert Ledger(local).reversed_total(_by_text(local, "again")["id"]) == pytest.approx(4.0)


def test_reversal_without_its_row_refuses(sides):
    local, other, _ = sides
    lid = _row(other, -30.0, "server spend", "2031-01-03 09:00:00")
    _undo(other, lid, 10.0, "a")
    other.execute("DELETE FROM ledger WHERE id = ?", (lid,))
    with pytest.raises(MergeRefused, match="not in the merge"):
        _merge(sides)
    assert local.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"] == 2


@pytest.mark.parametrize("card,refused", [("b", True), ("a", False)])
def test_both_sides_reversed_the_same_row(sides, card, refused):
    local, other, _ = sides
    for db, c in ((local, "a"), (other, card)):
        _undo(db, _row(db, -30.0, "shared", "2031-01-03 09:00:00"), 30.0, c)
    if refused:
        with pytest.raises(MergeRefused, match="more than its amount"):
            _merge(sides)
    else:  # one card, copied to both sides
        _merge(sides)
    assert Ledger(local).reversed_total(_by_text(local, "shared")["id"]) == pytest.approx(30.0)


def test_waiting_card_names_the_new_ids(sides):
    local, other, _ = sides
    lid = _row(other, -30.0, "server spend", "2031-01-03 09:00:00")
    other.execute(
        "INSERT INTO approval_requests(id, status, action_type, summary, payload) "
        "VALUES ('card', 'pending', 'ledger_reversal', 's', ?)",
        (json.dumps({"ledger_id": lid, "amount": 30.0, "rows": [{"id": lid}]}),))
    _merge(sides)
    payload = json.loads(local.execute(
        "SELECT payload FROM approval_requests WHERE id = 'card'").fetchone()["payload"])
    new = _by_text(local, "server spend")["id"]
    assert new != lid
    assert (payload["ledger_id"], payload["rows"][0]["id"]) == (new, new)


def test_a_row_on_another_project_is_a_different_row(sides):
    local, other, _ = sides
    _row(local, -30.0, "twin", "2031-01-03 09:00:00")
    lid = _row(other, -30.0, "twin", "2031-01-03 09:00:00", project_id="p1")
    _undo(other, lid, 10.0, "a")
    report = _merge(sides)
    assert report.inserted["ledger"] == 2
    rows = [dict(r) for r in local.execute(
        "SELECT * FROM ledger WHERE description = 'twin' ORDER BY id")]
    assert len(rows) == 2
    target = next(r for r in rows if r["project_id"] == "p1")
    assert Ledger(local).reversed_total(target["id"]) == pytest.approx(10.0)


def test_two_identical_source_rows_find_their_own_rows(sides):
    local, other, _ = sides
    _row(local, -30.0, "twin", "2031-01-03 09:00:00")
    _row(other, -30.0, "twin", "2031-01-03 09:00:00")
    second = _row(other, -30.0, "twin", "2031-01-03 09:00:00")
    _undo(other, second, 7.0, "a")
    _merge(sides)
    rows = [dict(r) for r in local.execute(
        "SELECT * FROM ledger WHERE description = 'twin' ORDER BY id")]
    assert len(rows) == 2
    assert Ledger(local).reversed_total(rows[0]["id"]) == 0.0
    assert Ledger(local).reversed_total(rows[1]["id"]) == pytest.approx(7.0)


def test_an_approved_card_names_the_new_ids(sides):
    local, other, _ = sides
    lid = _row(other, -30.0, "server spend", "2031-01-03 09:00:00")
    rev = _undo(other, lid, 10.0, "a")
    other.execute(
        "INSERT INTO approval_requests(id, status, action_type, summary, payload) "
        "VALUES ('card', 'approved', 'ledger_reversal', 's', ?)",
        (json.dumps({"ledger_id": lid, "amount": 10.0, "rows": [{"id": lid}],
                     "reversal_ledger_ids": [rev]}),))
    _merge(sides)
    payload = json.loads(local.execute(
        "SELECT payload FROM approval_requests WHERE id = 'card'").fetchone()["payload"])
    assert payload["ledger_id"] == _by_text(local, "server spend")["id"]
    assert payload["rows"][0]["id"] == payload["ledger_id"]
    assert payload["reversal_ledger_ids"] == [_by_text(local, "undo")["id"]]


def test_waiting_paid_expense_card_names_the_new_id(sides):
    local, other, _ = sides
    first = _row(other, -30.0, "first", "2031-01-03 09:00:00",
                 external_id="paid:x", project_id="p")
    _undo(other, first, 30.0, "a")
    other.execute(
        "INSERT INTO approval_requests(id, status, action_type, summary, payload) "
        "VALUES ('card', 'pending', 'paid_expense', 's', ?)",
        (json.dumps({"project_id": "p", "amount": 30.0, "receipt": "x",
                     "rebooks_id": first}),))
    _merge(sides)
    payload = json.loads(local.execute(
        "SELECT payload FROM approval_requests WHERE id = 'card'").fetchone()["payload"])
    new = _by_text(local, "first")["id"]
    assert new != first
    assert payload["rebooks_id"] == new


def test_both_sides_reversed_and_refunded_more_than_the_row_refuses(sides):
    local, other, _ = sides
    lid = _row(local, 40.0, "order", "2031-01-03 09:00:00", category=C.INCOME,
               project_id="p", external_id="order-1")
    _row(other, 40.0, "order", "2031-01-03 09:00:00", category=C.INCOME,
         project_id="p", external_id="order-1")
    _undo(local, lid, 10.0, "a")
    _row(other, -35.0, "refund", "2031-01-04 09:00:00", category=C.INCOME,
         project_id="p", external_id="order-1:refund:r1", refund_of="order-1")
    before = local.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"]
    with pytest.raises(MergeRefused, match="more than its amount"):
        _merge(sides)
    assert local.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"] == before


def test_both_sides_booked_the_same_receipt_again_refuses(sides):
    local, other, _ = sides
    lid_l = _row(local, -30.0, "first", "2031-01-03 09:00:00",
                 external_id="paid:x", project_id="p")
    lid_o = _row(other, -30.0, "first", "2031-01-03 09:00:00",
                 external_id="paid:x", project_id="p")
    # One reversal card, copied to both sides: counted once.
    _undo(local, lid_l, 30.0, "a")
    _undo(other, lid_o, 30.0, "a")
    _row(local, -30.0, "again local", "2031-01-04 09:00:00",
         external_id="paid:x:rebook:r1", project_id="p", rebooks_id=lid_l)
    _row(other, -30.0, "again other", "2031-01-04 09:00:00",
         external_id="paid:x:rebook:r2", project_id="p", rebooks_id=lid_o)
    before = local.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"]
    with pytest.raises(MergeRefused, match="same receipt again"):
        _merge(sides)
    assert local.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"] == before

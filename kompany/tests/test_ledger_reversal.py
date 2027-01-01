"""Reversing a ledger row in full or in parts (#210). Invented data only."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from kompany.core import subscription_fee
from kompany.core.approval_identity import Actor, ApprovalRefused
from kompany.core.engine import KompanyEngine
from kompany.core.ledger_reversal import request_ledger_reversal
from kompany.state.database_parts.migrations_extra import run_migrations_part2
from kompany.state.episodes_parts._collectors import collect_ledger_summary as _summary
from kompany.state.models import LedgerCategory, Project, ProjectType

OWNER = Actor("dashboard")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Co", 100.0)
    e.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    e.projects.create(Project(id="p2", name="Other", type=ProjectType.REVENUE))
    return e


def _estimate(e, amount=30.0, month="2031-03"):
    """An estimate row without a project, like the monthly fee."""
    e.ledger.record(
        amount=-amount,
        description=f"Subscription fee: invented {month}",
        category=LedgerCategory.SUBSCRIPTION_FEE,
        approved_by="auto",
    )
    return e.db.execute("SELECT MAX(id) AS id FROM ledger").fetchone()["id"]


def _receipt(e, receipt, amount=10.0, project="p1", by_founder=True):
    aid = e.request_paid_expense(project, amount, "invented tool", receipt,
                                 paid_by_founder=by_founder)["approval_id"]
    e.approve_request(aid, actor=OWNER)


def _reverse(e, ledger_id, amount=None, receipts=(), reason="estimate replaced"):
    return request_ledger_reversal(e, ledger_id, amount, reason, list(receipts))


def _reversals(e, ledger_id):
    return e.db.execute(
        "SELECT * FROM ledger WHERE reverses_id = ? ORDER BY id", (ledger_id,)
    ).fetchall()


def _audit(e, event):
    return e.db.execute(
        "SELECT detail FROM audit_log WHERE event_type = ?", (event,)
    ).fetchall()


def test_full_reversal_leaves_the_original_untouched(engine):
    lid = _estimate(engine)
    before = dict(engine.ledger.get_row(lid))
    res = _reverse(engine, lid)
    assert res["status"] == "pending_approval" and res["amount"] == 30.0
    assert engine.ledger.get_balance() == pytest.approx(70.0)  # nothing yet
    out = engine.approve_request(res["approval_id"], actor=OWNER)
    assert out["effect"]["status"] == "reversed"
    assert engine.ledger.get_balance() == pytest.approx(100.0)
    assert dict(engine.ledger.get_row(lid)) == before
    (row,) = _reversals(engine, lid)
    assert row["amount"] == 30.0
    assert row["category"] == "subscription_fee"
    assert row["project_id"] is None
    assert row["approved_by"] == "founder"
    assert engine.ledger.get_totals()["subscription_fee"] == pytest.approx(0.0)
    assert len(_audit(engine, "ledger.reversal_requested")) == 1
    assert len(_audit(engine, "ledger.reversal")) == 1


def test_parts_add_up_to_the_original_and_never_more(engine):
    lid = _estimate(engine)
    a = _reverse(engine, lid, 10.0)["approval_id"]
    b = _reverse(engine, lid, 15.0)["approval_id"]
    # Waiting cards count: only 5 left.
    with pytest.raises(ValueError, match="5.00 left"):
        _reverse(engine, lid, 6.0)
    c = _reverse(engine, lid)["approval_id"]  # the rest
    assert engine.approvals.get(c).payload["amount"] == pytest.approx(5.0)
    with pytest.raises(ValueError, match="nothing left"):
        _reverse(engine, lid)
    for aid in (a, b, c):
        assert engine.approve_request(aid, actor=OWNER)["effect"]["status"] == "reversed"
    assert engine.ledger.reversed_total(lid) == pytest.approx(30.0)
    assert engine.ledger.get_balance() == pytest.approx(100.0)


def test_snoozed_cards_still_count(engine):
    lid = _estimate(engine)
    engine.approvals.snooze(_reverse(engine, lid, 20.0)["approval_id"], 60)
    with pytest.raises(ValueError, match="10.00 left"):
        _reverse(engine, lid, 11.0)


def test_a_row_does_not_replace_itself(engine):
    _receipt(engine, "inv-1", by_founder=False)
    lid = engine.ledger.find_by_external_id("p1", "paid:inv-1")["id"]
    with pytest.raises(ValueError, match="book these receipts first"):
        _reverse(engine, lid, receipts=["inv-1"])


def test_founder_repayment_through_the_engine(engine):
    """#185 end to end: registration, money transaction, CLI, spend sums."""
    from kompany.core.founder_repayment import request_founder_repayment

    _receipt(engine, "inv-1", amount=30.0)
    spent = engine.ledger.spent_in_window()
    aid = request_founder_repayment(engine, 12.0, "T-1")["approval_id"]
    for approver in ("auto_approve_policy", "mcp"):
        with pytest.raises(ApprovalRefused):
            engine.approve_request(aid, actor=Actor(approver))
    out = engine.approve_request(aid, actor=OWNER)
    assert out["effect"]["status"] == "booked"
    engine.approve_request(aid, actor=OWNER)
    assert engine.ledger.owed_to_founder() == pytest.approx(18.0)
    assert engine.ledger.get_balance() == pytest.approx(88.0)
    assert engine.ledger.spent_in_window() == pytest.approx(spent)
    no = request_founder_repayment(engine, 1.0, "T-2")["approval_id"]
    out = engine.reject_request(no, reason="no", actor=OWNER)
    assert out["effect"] == {"status": "declined"}


def test_cli_repay_founder(engine, monkeypatch):
    from kompany.interfaces import cli

    monkeypatch.setattr(
        "kompany.interfaces.cli_parts.projects._get_engine", lambda config=None: engine
    )
    _receipt(engine, "inv-1", amount=30.0)
    run = CliRunner().invoke
    ok = run(cli.app, ["repay-founder", "12", "--reference", "T-1"])
    assert ok.exit_code == 0, ok.output
    assert engine.approvals.list_pending()[-1].id in ok.output
    assert run(cli.app, ["repay-founder", "19", "--reference", "T-2"]).exit_code == 1


# -- an expense the founder paid, and its debt -------------------------------


def _pair(e, receipt="inv-1"):
    expense = e.ledger.find_by_external_id("p1", f"paid:{receipt}")["id"]
    debt = e.db.execute(
        "SELECT id FROM ledger WHERE external_id = ?", (f"p1:paid:{receipt}",)
    ).fetchone()["id"]
    return expense, debt


def _books(e):
    return e.ledger.get_balance(), e.ledger.owed_to_founder()


@pytest.mark.parametrize("which", [0, 1])
def test_founder_paid_expense_and_debt_are_reversed_together(engine, which):
    _receipt(engine, "inv-1", amount=40.0)
    pair = _pair(engine)
    assert _books(engine) == (pytest.approx(100.0), pytest.approx(40.0))
    res = _reverse(engine, pair[which], reason="never happened")
    card = engine.approvals.get(res["approval_id"])
    assert [r["id"] for r in card.payload["rows"]] == list(pair)
    for text in (f"ledger row {pair[0]} ", f"ledger row {pair[1]} ",
                 "Balance 100.00, after 100.00", "owed to the founder 40.00, after 0.00"):
        assert text in card.summary
    out = engine.approve_request(card.id, actor=OWNER)["effect"]
    assert out["status"] == "reversed" and len(out["reversal_ledger_ids"]) == 2
    assert _books(engine) == (pytest.approx(100.0), pytest.approx(0.0))
    assert engine.project_budget("p1")["spent"] == 0.0
    # Approving again adds nothing.
    engine.approve_request(card.id, actor=OWNER)
    assert [len(_reversals(engine, i)) for i in pair] == [1, 1]


def test_partial_reversal_takes_the_same_from_both(engine):
    _receipt(engine, "inv-1", amount=40.0)
    expense, debt = _pair(engine)
    first = _reverse(engine, expense, 15.0)["approval_id"]
    # A card on the debt row counts against the same remainder.
    with pytest.raises(ValueError, match="25.00 left"):
        _reverse(engine, debt, 26.0)
    engine.approve_request(first, actor=OWNER)
    assert _books(engine) == (pytest.approx(100.0), pytest.approx(25.0))
    assert engine.ledger.reversed_total(expense) == engine.ledger.reversed_total(debt) == 15.0


@pytest.mark.parametrize("fail_at", ["second row", "stamp", "audit"])
def test_failure_in_the_middle_stores_nothing(engine, monkeypatch, fail_at):
    _receipt(engine, "inv-1", amount=40.0)
    expense, debt = _pair(engine)
    aid = _reverse(engine, expense)["approval_id"]
    before = engine.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"]
    with monkeypatch.context() as m:
        if fail_at == "second row":
            record = engine.ledger.record

            def broken(*args, **kw):
                if kw["category"] == LedgerCategory.FOUNDER_ADVANCE:
                    raise RuntimeError("disk full")
                return record(*args, **kw)

            m.setattr(engine.ledger, "record", broken)
        elif fail_at == "stamp":
            def broken(*args, **kw):
                raise RuntimeError("disk full")

            m.setattr(engine.approvals, "update_payload", broken)
        else:
            write = engine.audit.record

            def broken(event, *args, **kw):
                if event == "ledger.reversal":
                    raise RuntimeError("disk full")
                return write(event, *args, **kw)

            m.setattr(engine.audit, "record", broken)
        try:
            engine.approve_request(aid, actor=OWNER)
        except RuntimeError:
            pass
    assert engine.db.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"] == before
    assert _books(engine) == (pytest.approx(100.0), pytest.approx(40.0))
    assert not engine.approvals.get(aid).payload.get("effect_applied")
    # The card can still be carried out.
    assert engine.approve_request(aid, actor=OWNER)["effect"]["status"] == "reversed"
    assert _books(engine) == (pytest.approx(100.0), pytest.approx(0.0))


def test_repaid_advance_is_refused_until_the_repayment_is_dealt_with(engine):
    from kompany.core.founder_repayment import request_founder_repayment

    _receipt(engine, "inv-1", amount=40.0)
    expense, _ = _pair(engine)
    waiting = _reverse(engine, expense)["approval_id"]
    aid = request_founder_repayment(engine, 30.0, "T-1")["approval_id"]
    engine.approve_request(aid, actor=OWNER)
    # On approval and on a new request.
    out = engine.approve_request(waiting, actor=OWNER)["effect"]
    assert out["status"] == "refused" and "Deal with the repayment first" in out["detail"]
    assert _reversals(engine, expense) == []
    engine.reject_request(waiting, actor=OWNER)
    # The refusal says by how much; exactly to 0 passes.
    with pytest.raises(ValueError, match="1.00 below 0"):
        _reverse(engine, expense, 11.0)
    assert _reverse(engine, expense, 10.0)["owed_after"] == pytest.approx(0.0)


def test_repayment_against_the_total_debt_limits_every_reversal(engine):
    """Two receipts, one repayment that names neither of them."""
    from kompany.core.founder_repayment import request_founder_repayment

    _receipt(engine, "inv-1", amount=40.0)
    _receipt(engine, "inv-2", amount=25.0)
    aid = request_founder_repayment(engine, 25.0, "T-1")["approval_id"]
    engine.approve_request(aid, actor=OWNER)  # 40 still owed
    first, _ = _pair(engine, "inv-1")
    second, _ = _pair(engine, "inv-2")
    out = engine.approve_request(_reverse(engine, first)["approval_id"], actor=OWNER)["effect"]
    assert out["status"] == "reversed" and out["owed_to_founder"] == pytest.approx(0.0)
    with pytest.raises(ValueError, match="25.00 below 0.*Deal with the repayment first"):
        _reverse(engine, second)
    assert _books(engine) == (pytest.approx(75.0), pytest.approx(0.0))


@pytest.mark.parametrize("repaid", [False, True])
def test_the_debt_row_never_goes_alone(engine, repaid):
    from kompany.core.founder_repayment import request_founder_repayment

    _receipt(engine, "inv-1", amount=40.0)
    expense, debt = _pair(engine)
    if repaid:
        aid = request_founder_repayment(engine, 40.0, "T-1")["approval_id"]
        engine.approve_request(aid, actor=OWNER)
        with pytest.raises(ValueError, match="40.00 below 0"):
            _reverse(engine, debt)
        return
    assert [r["id"] for r in _reverse(engine, debt)["rows"]] == [expense, debt]


def test_an_advance_without_an_expense_follows_the_debt_limit(engine):
    for amount, key in ((40.0, "a"), (-30.0, "repay:t")):
        engine.ledger.record(amount=amount, description="invented",
                             category=LedgerCategory.FOUNDER_ADVANCE, external_id=key)
    lid = engine.db.execute("SELECT id FROM ledger WHERE external_id = 'a'").fetchone()["id"]
    with pytest.raises(ValueError, match="30.00 below 0"):
        _reverse(engine, lid)
    aid = _reverse(engine, lid, 10.0)["approval_id"]
    assert engine.approve_request(aid, actor=OWNER)["effect"]["status"] == "reversed"
    assert engine.ledger.owed_to_founder() == pytest.approx(0.0)
    # Undoing the repayment itself is how it is dealt with.
    rid = engine.db.execute(
        "SELECT id FROM ledger WHERE external_id = 'repay:t'").fetchone()["id"]
    assert _reverse(engine, rid)["owed_after"] == pytest.approx(30.0)


def test_card_does_not_book_on_a_row_it_does_not_name(engine):
    """After a merge the same id can be another row."""
    lid = _estimate(engine)
    aid = _reverse(engine, lid)["approval_id"]
    engine.db.execute("UPDATE ledger SET description = 'another row' WHERE id = ?", (lid,))
    engine.db.commit()
    out = engine.approve_request(aid, actor=OWNER)["effect"]
    assert out["status"] == "refused" and "named on this card" in out["detail"]
    assert _reversals(engine, lid) == []


def test_a_reversed_receipt_replaces_nothing(engine):
    lid = _estimate(engine)
    _receipt(engine, "inv-1", by_founder=False)
    rid = engine.ledger.find_by_external_id("p1", "paid:inv-1")["id"]
    engine.approve_request(_reverse(engine, rid)["approval_id"], actor=OWNER)
    with pytest.raises(ValueError, match="book these receipts first"):
        _reverse(engine, lid, receipts=["inv-1"])


def test_one_card_lands_once(engine):
    lid = _estimate(engine)
    aid = _reverse(engine, lid, 10.0)["approval_id"]
    engine.approve_request(aid, actor=OWNER)
    engine.approve_request(aid, actor=OWNER)
    assert len(_reversals(engine, lid)) == 1
    # Even when the stamp is lost, the key stops a second row.
    card = engine.approvals.get(aid)
    from kompany.core.ledger_reversal import approve_ledger_reversal

    card.payload["effect_applied"] = False
    with engine.db.write_transaction():
        assert approve_ledger_reversal(engine, card)["status"] == "already_reversed"
    assert len(_reversals(engine, lid)) == 1


def test_unique_index_covers_rows_without_project(engine):
    lid = _estimate(engine)
    engine.ledger.record(amount=1.0, description="r", category=LedgerCategory.SUBSCRIPTION_FEE,
                         external_id="reversal:x", reverses_id=lid)
    with pytest.raises(sqlite3.IntegrityError):
        engine.ledger.record(amount=1.0, description="r",
                             category=LedgerCategory.SUBSCRIPTION_FEE,
                             external_id="reversal:x", reverses_id=lid)


def test_approval_checks_the_limit_again(engine):
    lid = _estimate(engine)
    aid = _reverse(engine, lid, 20.0)["approval_id"]
    # Another reversal landed meanwhile outside the card flow.
    engine.ledger.book_reversal(lid, 20.0, "reversal:other", "invented", "master")
    out = engine.approve_request(aid, actor=OWNER)
    assert out["effect"]["status"] == "refused"
    assert "10.00 left" in out["effect"]["detail"]
    assert engine.ledger.reversed_total(lid) == pytest.approx(20.0)
    assert not engine.approvals.get(aid).payload.get("effect_applied")
    assert len(_audit(engine, "approval_effect.nothing_booked")) == 1


def test_receipts_must_be_booked_first_on_any_project(engine):
    lid = _estimate(engine)
    with pytest.raises(ValueError, match="book these receipts first.*inv-2"):
        _reverse(engine, lid, receipts=["inv-1", "inv-2"])
    _receipt(engine, "inv-1", project="p1")
    _receipt(engine, "inv-2", project="p2")
    aid = _reverse(engine, lid, receipts=["inv-1", "paid:inv-2", " inv-1 "])["approval_id"]
    payload = engine.approvals.get(aid).payload
    assert payload["replaced_by"] == ["inv-1", "inv-2"]
    engine.approve_request(aid, actor=OWNER)
    (row,) = _reversals(engine, lid)
    assert "inv-1" in row["description"] and "inv-2" in row["description"]
    assert "inv-2" in _audit(engine, "ledger.reversal")[0]["detail"]


def test_approval_checks_the_receipts_again(engine):
    lid = _estimate(engine)
    _receipt(engine, "inv-1")
    aid = _reverse(engine, lid, receipts=["inv-1"])["approval_id"]
    engine.db.execute("UPDATE ledger SET external_id = 'gone' WHERE external_id = 'paid:inv-1'")
    engine.db.commit()
    assert engine.approve_request(aid, actor=OWNER)["effect"]["status"] == "refused"
    assert _reversals(engine, lid) == []


def test_old_doubled_receipt_key_counts_as_booked(engine):
    lid = _estimate(engine)
    engine.ledger.record(amount=-10.0, description="old", category=LedgerCategory.EXPENSE,
                         project_id="p1", external_id="paid:paid:inv-9")
    assert _reverse(engine, lid, receipts=["inv-9"])["status"] == "pending_approval"


@pytest.mark.parametrize(
    "args,match",
    [
        ((999, None, "x"), "does not exist"),
        (("LID", 0.0, "x"), "> 0"),
        (("LID", float("nan"), "x"), "> 0"),
        (("LID", -1.0, "x"), "> 0"),
        (("LID", 31.0, "x"), "30.00 left"),
        (("LID", None, " "), "reason"),
    ],
)
def test_invalid_input(engine, args, match):
    lid = _estimate(engine)
    args = tuple(lid if a == "LID" else a for a in args)
    with pytest.raises(ValueError, match=match):
        request_ledger_reversal(engine, args[0], args[1], args[2], [])
    assert engine.approvals.list_pending() == []


@pytest.mark.parametrize("bad", [10**30, 2**63, -1, 0, "abc", "1.5", "", None])
def test_impossible_row_id_is_a_plain_refusal(engine, bad):
    with pytest.raises(ValueError, match="not a ledger row id"):
        _reverse(engine, bad)


@pytest.mark.parametrize("bad", ["9" * 40, "0", "abc", "-5"])
def test_impossible_row_id_on_the_command_line(engine, monkeypatch, bad):
    from kompany.interfaces import cli

    monkeypatch.setattr(
        "kompany.interfaces.cli_parts.projects._get_engine", lambda config=None: engine
    )
    args = ["reverse", "--reason", "x", "--", bad] if bad == "-5" else ["reverse", bad, "--reason", "x"]
    r = CliRunner().invoke(cli.app, args)
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit)
    assert "not a ledger row id" in r.output
    # Without ``--`` a negative number reads as an option: refused as well.
    r = CliRunner().invoke(cli.app, ["reverse", "-5", "--reason", "x"])
    assert r.exit_code == 2 and isinstance(r.exception, SystemExit)


def test_card_and_panel_say_which_month(engine, monkeypatch):
    from kompany.interfaces import cli

    monkeypatch.setattr(
        "kompany.interfaces.cli_parts.projects._get_engine", lambda config=None: engine
    )
    fee = _estimate(engine, month="2031-03")
    engine.ledger.record(amount=-4.0, description="tool", category=LedgerCategory.EXPENSE,
                         timestamp="2031-02-10 08:00:00")
    other = engine.db.execute("SELECT MAX(id) AS id FROM ledger").fetchone()["id"]
    for lid, texts in (
        (fee, ["fee for 2031-03 will not be booked again"]),
        (other, ["Counts in 2031-02, the month of the reversed row"]),
    ):
        out = CliRunner().invoke(cli.app, ["reverse", str(lid), "--reason", "x"])
        assert out.exit_code == 0, out.output
        panel = " ".join(out.output.replace("│", " ").split())
        card = engine.approvals.list_pending()[-1].summary
        for text in texts:
            assert text in panel and text in card
        assert "Counts in" in panel and "Counts in" in card
    assert "subscription fee" not in card  # only fees get that sentence


def test_receipt_booked_again_replaces_by_its_new_row(engine):
    lid = _estimate(engine)
    _receipt(engine, "inv-1", by_founder=False)
    first = engine.ledger.find_by_external_id("p1", "paid:inv-1")["id"]
    engine.approve_request(_reverse(engine, first)["approval_id"], actor=OWNER)
    _receipt(engine, "inv-1", by_founder=False)
    assert _reverse(engine, lid, receipts=["inv-1"])["replaced_by"] == ["inv-1"]


def test_booking_itself_checks_the_debt(engine):
    """Whoever calls ``book_reversal``: the debt never goes below 0."""
    engine.ledger.record(amount=40.0, description="a", category=LedgerCategory.FOUNDER_ADVANCE,
                         external_id="a")
    lid = engine.db.execute("SELECT id FROM ledger WHERE external_id = 'a'").fetchone()["id"]
    engine.ledger.record(amount=-30.0, description="b", category=LedgerCategory.FOUNDER_ADVANCE,
                         external_id="repay:t")
    with pytest.raises(ValueError, match="30.00 below 0"):
        engine.ledger.book_reversal(lid, 40.0, "reversal:x", "x", "founder")
    engine.ledger.book_reversal(lid, 10.0, "reversal:x", "x", "founder")
    assert engine.ledger.owed_to_founder() == pytest.approx(0.0)


def test_only_whole_cents_unless_it_is_the_rest(engine):
    lid = _estimate(engine)
    for bad in (10.004, 0.001):
        with pytest.raises(ValueError, match="whole cents"):
            _reverse(engine, lid, bad)
    # AI costs are fractions of a cent; the whole of one can be reversed.
    engine.ledger.record(amount=-0.0034, description="AI: x", category=LedgerCategory.AI_COST)
    ai = engine.db.execute("SELECT MAX(id) AS id FROM ledger").fetchone()["id"]
    aid = _reverse(engine, ai)["approval_id"]
    assert "Reverse 0.003400 of" in engine.approvals.get(aid).summary
    engine.approve_request(aid, actor=OWNER)
    assert engine.ledger.open_amount(engine.ledger.get_row(ai)) == pytest.approx(0.0)


def test_the_cli_panel_shows_a_fractional_cent_amount(engine, monkeypatch):
    from kompany.interfaces import cli

    monkeypatch.setattr(
        "kompany.interfaces.cli_parts.projects._get_engine", lambda config=None: engine
    )
    engine.ledger.record(amount=-0.0034, description="AI: x", category=LedgerCategory.AI_COST)
    ai = engine.db.execute("SELECT MAX(id) AS id FROM ledger").fetchone()["id"]
    out = CliRunner().invoke(cli.app, ["reverse", str(ai), "--reason", "x"])
    assert out.exit_code == 0, out.output
    panel = " ".join(out.output.replace("│", " ").split())
    assert f"reverse 0.003400 of ledger row {ai}" in panel
    assert "reverse 0.00 " not in panel


def test_a_reversal_is_not_reversed(engine):
    lid = _estimate(engine)
    engine.approve_request(_reverse(engine, lid, 5.0)["approval_id"], actor=OWNER)
    rid = _reversals(engine, lid)[0]["id"]
    with pytest.raises(ValueError, match="itself a reversal"):
        _reverse(engine, rid)


@pytest.mark.parametrize("approver", ["auto_approve_policy", "system", "mcp", "telegram", "api"])
def test_only_the_founder_can_approve(engine, approver):
    lid = _estimate(engine)
    aid = _reverse(engine, lid)["approval_id"]
    with pytest.raises(ApprovalRefused):
        engine.approve_request(aid, actor=Actor(approver))
    assert _reversals(engine, lid) == []


def test_reject_books_nothing(engine):
    lid = _estimate(engine)
    aid = _reverse(engine, lid)["approval_id"]
    out = engine.reject_request(aid, reason="no", actor=OWNER)
    assert out["effect"] == {"status": "declined"}
    assert _reversals(engine, lid) == []
    assert len(_audit(engine, "ledger.reversal_rejected")) == 1
    # A declined card no longer holds the amount.
    assert _reverse(engine, lid)["amount"] == 30.0


def test_reversing_a_project_expense_restores_the_envelope(engine):
    engine.fund_project("p1", 20.0)
    _receipt(engine, "inv-1", amount=8.0, by_founder=False)
    lid = engine.ledger.find_by_external_id("p1", "paid:inv-1")["id"]
    engine.approve_request(_reverse(engine, lid, 3.0)["approval_id"], actor=OWNER)
    assert engine.project_budget("p1")["spent"] == pytest.approx(5.0)
    summary = _summary(engine.db, "p1", [])
    assert summary.total_income == 0.0
    assert summary.total_expense == pytest.approx(-5.0)


def test_reversing_income_lowers_income_not_spend(engine):
    engine.ledger.record(amount=40.0, description="sale", category=LedgerCategory.INCOME,
                         project_id="p1", external_id="order-1")
    lid = engine.ledger.find_by_external_id("p1", "order-1")["id"]
    engine.approve_request(_reverse(engine, lid, 10.0)["approval_id"], actor=OWNER)
    assert engine.ledger.revenue_for_project("p1")["net"] == pytest.approx(30.0)
    assert engine.ledger.spent_in_window() == 0.0
    assert engine.ledger.recent_burn_rate() == 0.0
    summary = _summary(engine.db, "p1", [])
    assert (summary.total_income, summary.total_expense) == (pytest.approx(30.0), 0.0)


def test_founder_repayment_rows_are_not_spend(engine):
    engine.ledger.record(amount=-25.0, description="repaid", category=LedgerCategory.FOUNDER_ADVANCE,
                         external_id="repay:invented")
    engine.ledger.record(amount=-4.0, description="tool", category=LedgerCategory.EXPENSE)
    assert engine.ledger.spent_in_window() == pytest.approx(4.0)
    assert engine.ledger.recent_burn_rate(24) == pytest.approx(4.0 / 24)


def _fee_settings():
    return SimpleNamespace(model_source=SimpleNamespace(
        billing_mode="subscription", monthly_fee_usd=30.0, kind="invented"))


def test_subscription_fee_ignores_reversal_rows(engine, monkeypatch):
    lid = _estimate(engine, month="2031-03")
    # The reversal names next month in its reason.
    engine.approve_request(
        _reverse(engine, lid, reason="replaced, see 2031-04")["approval_id"], actor=OWNER
    )
    monkeypatch.setattr(subscription_fee, "_utcnow",
                        lambda: datetime(2031, 3, 20, tzinfo=UTC))
    assert subscription_fee.book_subscription_fee_if_due(
        _fee_settings(), engine.db, engine.ledger) is None  # March still booked
    monkeypatch.setattr(subscription_fee, "_utcnow",
                        lambda: datetime(2031, 4, 2, tzinfo=UTC))
    assert subscription_fee.book_subscription_fee_if_due(
        _fee_settings(), engine.db, engine.ledger) is not None


def test_migration_runs_twice_on_an_old_ledger(tmp_path):
    from kompany.state.database import Database

    db = Database(tmp_path / "d")
    conn = db.conn
    conn.execute("DROP INDEX idx_ledger_reversal")
    conn.execute("ALTER TABLE ledger DROP COLUMN reverses_id")
    conn.execute("DROP INDEX idx_ledger_rebooks")
    conn.execute("ALTER TABLE ledger DROP COLUMN rebooks_id")
    conn.execute("INSERT INTO ledger (amount, balance_after, description, category) "
                 "VALUES (-1, -1, 'old', 'expense')")
    conn.commit()
    run_migrations_part2(conn)
    run_migrations_part2(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ledger)")}
    assert {"reverses_id", "rebooks_id"} <= cols
    idx = {r[1] for r in conn.execute("PRAGMA index_list(ledger)")}
    assert {"idx_ledger_reversal", "idx_ledger_rebooks"} <= idx
    assert tuple(conn.execute("SELECT reverses_id FROM ledger").fetchone()) == (None,)
    db.close()


def test_reversing_founder_capital_stays_out_of_revenue(engine):
    lid = engine.db.execute(
        "SELECT id FROM ledger WHERE approved_by = 'master' ORDER BY id LIMIT 1"
    ).fetchone()["id"]
    engine.approve_request(_reverse(engine, lid, 5.0)["approval_id"], actor=OWNER)
    assert _reversals(engine, lid)[0]["approved_by"] == "master"
    assert engine.ledger.total_sales_revenue() == 0.0


def test_cli_reverse(engine, monkeypatch, tmp_path):
    from kompany.interfaces import cli

    for mod in ("projects", "approvals"):
        monkeypatch.setattr(
            f"kompany.interfaces.cli_parts.{mod}._get_engine", lambda config=None: engine
        )
    lid = _estimate(engine)
    _receipt(engine, "inv-1")
    run = CliRunner().invoke
    r = run(cli.app, ["reverse", str(lid), "12.5", "--reason", "estimate replaced",
                      "--replaced-by", "inv-1"])
    assert r.exit_code == 0, r.output
    aid = engine.approvals.list_pending()[-1].id
    assert aid in r.output
    words = tmp_path / "owner-words.txt"
    words.write_text("Yes. (made-up text)", encoding="utf-8")
    assert run(cli.app, ["approve", aid, "--as", "cfo",
                         "--owner-words-file", str(words)]).exit_code == 0
    assert engine.ledger.reversed_total(lid) == pytest.approx(12.5)
    bad = run(cli.app, ["reverse", str(lid), "--reason", "x", "--replaced-by", "nope"])
    assert bad.exit_code == 1 and "book these receipts first" in bad.output
    assert "repay-founder" in run(cli.app, ["--help"]).output

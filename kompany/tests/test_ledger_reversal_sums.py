"""Every sum over the ledger after a reversal (#210). Invented data only.

Rule: a reversal counts where the row it reverses counts, in that row's
period and on that row's side. Lists of what was booked in a period (founder
report, diary) show it on its own booking date.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from kompany.core import workflow_inputs
from kompany.core.engine import KompanyEngine
from kompany.state.episodes_parts._collectors import collect_ledger_summary
from kompany.state.models import LedgerCategory as C
from kompany.state.models import Project, ProjectType


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Co", 1000.0)
    e.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    return e


def _add(e, amount, category=C.EXPENSE, **kw):
    kw.setdefault("project_id", "p1")
    e.ledger.record(amount=amount, description=kw.pop("description", "row"),
                    category=category, **kw)
    return e.db.execute("SELECT MAX(id) AS id FROM ledger").fetchone()["id"]


def _undo(e, ledger_id, amount):
    return e.ledger.book_reversal(
        ledger_id, amount, f"reversal:{ledger_id}", "undo", "founder")[0]


def _ago(days):
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def _expenses(e):
    """33 stands, 30 is reversed."""
    _add(e, -33.0)
    _undo(e, _add(e, -30.0), 30.0)


def test_spent_in_window(engine):
    _expenses(engine)
    assert engine.ledger.spent_in_window() == pytest.approx(33.0)


def test_spent_in_window_uses_the_period_of_the_original(engine):
    old = _add(engine, -30.0, timestamp=_ago(20))
    _add(engine, -33.0)
    _undo(engine, old, 30.0)  # today
    assert engine.ledger.spent_in_window(7) == pytest.approx(33.0)
    assert engine.ledger.spent_in_window(30) == pytest.approx(33.0)


def test_recent_burn_rate(engine):
    _expenses(engine)
    assert engine.ledger.recent_burn_rate(24) == pytest.approx(33.0 / 24)


def test_runway_input_of_the_watchdog(engine, monkeypatch):
    from types import SimpleNamespace

    _expenses(engine)
    targets = SimpleNamespace(deadline="2099-01-01", model_dump=lambda mode: {})
    monkeypatch.setattr(engine, "get_targets", lambda: targets)
    assert engine._runway_snapshot()["burn_rate"] == pytest.approx(33.0 / 24)


def test_workflow_inputs(engine):
    _expenses(engine)
    _undo(engine, _add(engine, 40.0, C.INCOME, external_id="o1"), 10.0)
    src = workflow_inputs._SOURCES
    assert src["company.spend_last_7d_usd"](engine) == pytest.approx(33.0)
    assert src["company.revenue_last_7d_usd"](engine) == pytest.approx(30.0)


def test_revenue_in_window_uses_the_period_of_the_original(engine):
    old = _add(engine, 40.0, C.INCOME, external_id="o1", timestamp=_ago(20))
    _add(engine, 25.0, C.INCOME, external_id="o2")
    _undo(engine, old, 40.0)
    assert engine.ledger.revenue_in_window(7) == pytest.approx(25.0)
    assert engine.ledger.revenue_in_window(30) == pytest.approx(25.0)


def test_revenue_for_project_and_total_sales(engine):
    sale = _add(engine, 40.0, C.INCOME, external_id="o1")
    refund = _add(engine, -10.0, C.INCOME, external_id="o1:refund", refund_of="o1")
    _undo(engine, sale, 5.0)
    _undo(engine, refund, 4.0)
    assert engine.ledger.revenue_for_project("p1") == {
        "gross": pytest.approx(35.0), "refunded": pytest.approx(6.0),
        "net": pytest.approx(29.0),
    }
    assert engine.ledger.total_sales_revenue() == pytest.approx(29.0)


def test_founder_capital_is_no_revenue_whoever_reverses_it(engine):
    capital = engine.db.execute(
        "SELECT id FROM ledger WHERE approved_by = 'master'").fetchone()["id"]
    _add(engine, 25.0, C.INCOME, external_id="o1")
    _undo(engine, capital, 100.0)
    assert engine.ledger.revenue_in_window() == pytest.approx(25.0)
    assert engine.ledger.total_sales_revenue() == pytest.approx(25.0)


def test_refund_and_reversal_share_one_limit(engine):
    engine.book_revenue("p1", 40.0, "sale", "o1")
    sale = engine.ledger.find_by_external_id("p1", "o1")["id"]
    engine.refund_revenue("p1", "o1", 10.0, refund_id="r1")
    with pytest.raises(ValueError, match="30.00 left"):
        _undo(engine, sale, 31.0)
    _undo(engine, sale, 25.0)
    with pytest.raises(ValueError, match="exceeds"):
        engine.refund_revenue("p1", "o1", 6.0, refund_id="r2")
    engine.refund_revenue("p1", "o1", 5.0, refund_id="r2")
    assert engine.ledger.revenue_for_project("p1")["net"] == pytest.approx(0.0)


def test_reversed_sale_takes_no_refund(engine):
    engine.book_revenue("p1", 100.0, "sale", "o1")
    _undo(engine, engine.ledger.find_by_external_id("p1", "o1")["id"], 100.0)
    with pytest.raises(ValueError, match="refund amount"):
        engine.refund_revenue("p1", "o1")
    with pytest.raises(ValueError, match="exceeds"):
        engine.refund_revenue("p1", "o1", 1.0)
    assert engine.ledger.revenue_for_project("p1") == {"gross": 0.0, "refunded": 0.0, "net": 0.0}
    assert engine.ledger.total_sales_revenue() == 0.0


def test_refunded_sale_takes_no_reversal(engine):
    from kompany.core.approval_identity import Actor
    from kompany.core.ledger_reversal import request_ledger_reversal

    engine.book_revenue("p1", 50.0, "sale", "o1")
    sale = engine.ledger.find_by_external_id("p1", "o1")["id"]
    waiting = request_ledger_reversal(engine, sale, None, "wrong", [])["approval_id"]
    engine.refund_revenue("p1", "o1")
    with pytest.raises(ValueError, match="nothing left"):
        request_ledger_reversal(engine, sale, None, "wrong", [])
    out = engine.approve_request(waiting, actor=Actor("dashboard"))
    assert out["effect"]["status"] == "refused"
    assert engine.ledger.total_sales_revenue() == pytest.approx(0.0)


def test_refund_limit_and_booking_are_one_transaction(engine, monkeypatch):
    engine.book_revenue("p1", 50.0, "sale", "o1")
    book, seen = engine.ledger.book_once, []

    def spy(*args, **kw):
        seen.append(engine.db.conn.in_transaction)
        return book(*args, **kw)

    monkeypatch.setattr(engine.ledger, "book_once", spy)
    engine.refund_revenue("p1", "o1", 10.0)
    assert seen == [True]


def test_project_envelope(engine):
    _expenses(engine)
    assert engine.ledger.spent_for_project("p1") == pytest.approx(33.0)
    assert engine.project_budget("p1")["spent"] == pytest.approx(33.0)


def test_owed_to_founder(engine):
    debt = _add(engine, 30.0, C.FOUNDER_ADVANCE, project_id=None)
    _undo(engine, debt, 10.0)
    assert engine.ledger.owed_to_founder() == pytest.approx(20.0)
    assert engine.ledger.spent_in_window() == 0.0


def test_category_totals_and_cfo_summary(engine):
    _expenses(engine)
    _undo(engine, _add(engine, -9.0, C.AI_COST), 4.0)
    summary = engine.registry.get("cfo").get_summary()
    assert summary["total_expenses"] == pytest.approx(-33.0)
    assert summary["total_ai_costs"] == pytest.approx(-5.0)
    assert engine.ledger.get_totals()["expense"] == pytest.approx(-33.0)


def test_cost_of_a_run(engine, monkeypatch):
    from kompany.interfaces.api_parts import channel

    monkeypatch.setattr(channel, "get_engine", lambda: engine)
    row = _add(engine, -9.0, C.AI_COST, run_id="run-1")
    _undo(engine, row, 4.0)
    assert channel.channel_run_cost("run-1")["total_cost"] == pytest.approx(5.0)
    # A reversal booked inside another run is not a cost of that run.
    engine.db.execute("UPDATE ledger SET run_id = 'run-2' WHERE reverses_id = ?", (row,))
    engine.db.commit()
    assert channel.channel_run_cost("run-2")["total_cost"] == 0.0
    assert channel.channel_run_cost("run-1")["total_cost"] == pytest.approx(5.0)


def test_total_ai_cost_of_the_board(engine, monkeypatch):
    from kompany.interfaces.api_parts import system

    monkeypatch.setattr(system, "get_engine", lambda: engine)
    _undo(engine, _add(engine, -9.0, C.AI_COST), 4.0)
    fn = next(f for f in vars(system).values()
              if callable(f) and "row_count" in getattr(getattr(f, "__code__", None),
                                                        "co_varnames", ()))
    assert fn()["total_usd"] == pytest.approx(5.0)


def test_agent_activity_nets_a_reversal_into_the_spend_line(engine):
    from kompany.core.activity_replay import recent_activity

    row = _add(engine, -9.0, C.AI_COST, description="AI: cto review")
    engine.ledger.book_reversal(row, 4.0, "reversal:a", "Reversal of 'AI: cto review'", "founder")
    lines = recent_activity(engine, "cto")["lines"]
    (spend,) = [x for x in lines if x["kind"] == "spend"]
    assert spend["text"] == "$5.000"
    engine.ledger.book_reversal(row, 5.0, "reversal:b", "Reversal of 'AI: cto review'", "founder")
    lines = recent_activity(engine, "cto")["lines"]
    assert [x for x in lines if x["kind"] == "spend"] == []


def test_episode_summary(engine):
    _expenses(engine)
    _undo(engine, _add(engine, 40.0, C.INCOME, external_id="o1"), 10.0)
    s = collect_ledger_summary(engine.db, "p1", [])
    assert (s.total_income, s.total_expense) == (pytest.approx(30.0), pytest.approx(-33.0))


def test_founder_report(engine):
    from kompany.core.founder_report import gather_report_data

    old = _add(engine, -30.0, timestamp=_ago(20))
    _add(engine, -33.0)
    _undo(engine, old, 30.0)
    data = gather_report_data(engine, 24)
    assert data["ai_spend_window"] == pytest.approx(33.0)
    # The list by category is a journal: the reversal was booked today.
    (row,) = [r for r in data["ledger"] if r["category"] == "expense"]
    assert (row["entries"], row["net"]) == (2, pytest.approx(-3.0))


def test_diary_mood_counts_no_reversal_as_income(engine):
    from kompany.core import anima

    refund = _add(engine, -10.0, C.INCOME, external_id="o1:refund", refund_of="o1")
    engine.db.execute("UPDATE ledger SET timestamp = ? WHERE id != ?", (_ago(3), refund))
    engine.db.commit()
    _undo(engine, refund, 10.0)  # positive income row
    cls = next(c for c in vars(anima).values()
               if isinstance(c, type) and hasattr(c, "emotion_tick"))
    actions = cls(engine).emotion_tick()
    assert not [a for a in actions if a.startswith("anima_nudge:income")]


def test_balance_and_doctor(engine):
    from kompany.core.doctor_checks import check_ledger

    _expenses(engine)
    assert engine.ledger.get_balance() == pytest.approx(967.0)
    assert check_ledger(engine)["status"] == "ok"


def test_revenue_refunds_are_not_spending(engine):
    engine.book_revenue("p1", 40.0, "sale", "o1")
    refund = engine.refund_revenue("p1", "o1", 10.0)["entry"]
    assert engine.ledger.spent_in_window() == 0.0
    assert engine.ledger.recent_burn_rate(24) == 0.0
    # Reversing part of the refund keeps it on the income side: no spend.
    _undo(engine, refund["id"], 4.0)
    assert engine.ledger.spent_in_window() == 0.0
    assert engine.ledger.recent_burn_rate(24) == 0.0
    # Expenses still count beside them.
    _add(engine, -33.0)
    assert engine.ledger.spent_in_window() == pytest.approx(33.0)


def test_episode_summary_puts_a_refund_and_its_reversal_on_income(engine):
    engine.book_revenue("p1", 40.0, "sale", "o1")
    refund = engine.refund_revenue("p1", "o1", 10.0)["entry"]
    _undo(engine, refund["id"], 4.0)
    s = collect_ledger_summary(engine.db, "p1", [])
    assert (s.total_income, s.total_expense) == (pytest.approx(34.0), pytest.approx(0.0))


@pytest.mark.parametrize("refund_id", [None, "r1"])
def test_refund_after_its_reversal_books_a_new_row(engine, refund_id):
    engine.book_revenue("p1", 40.0, "sale", "o1")
    first = engine.refund_revenue("p1", "o1", 10.0, refund_id=refund_id)["entry"]
    _undo(engine, first["id"], 10.0)
    again = engine.refund_revenue("p1", "o1", 10.0, refund_id=refund_id)
    assert again["created"] is True and again["entry"]["id"] != first["id"]
    assert again["entry"]["rebooks_id"] == first["id"]
    assert again["entry"]["refund_of"] == "o1"
    assert again["entry"]["amount"] == pytest.approx(-10.0)
    assert engine.refund_revenue("p1", "o1", 10.0, refund_id=refund_id)["created"] is False
    assert engine.ledger.revenue_for_project("p1")["refunded"] == pytest.approx(10.0)
    # Reversing the new row lets a third one book and point at it.
    _undo(engine, again["entry"]["id"], 10.0)
    third = engine.refund_revenue("p1", "o1", 10.0, refund_id=refund_id)["entry"]
    assert third["id"] != again["entry"]["id"] and third["rebooks_id"] == again["entry"]["id"]

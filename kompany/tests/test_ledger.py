"""Tests for the company ledger — balance tracking, AI costs, totals."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from kompany.state.database import Database
from kompany.state.ledger import Ledger
from kompany.state.models import LedgerCategory


@pytest.fixture
def ledger(tmp_path):
    db = Database(tmp_path)
    return Ledger(db)


def test_initial_balance_is_zero(ledger):
    assert ledger.get_balance() == 0.0


def test_record_income(ledger):
    entry = ledger.record(
        amount=50.0,
        description="Initial capital",
        category=LedgerCategory.INCOME,
        approved_by="master",
    )
    assert entry.amount == 50.0
    assert entry.balance_after == 50.0
    assert ledger.get_balance() == 50.0


def test_record_expense_reduces_balance(ledger):
    ledger.record(amount=100.0, description="Capital", category=LedgerCategory.INCOME)
    ledger.record(amount=-30.0, description="Purchase", category=LedgerCategory.EXPENSE)
    assert ledger.get_balance() == 70.0


def test_balance_can_go_negative(ledger):
    """Core principle: balance can go negative — mission persists."""
    ledger.record(amount=10.0, description="Capital", category=LedgerCategory.INCOME)
    ledger.record(amount=-25.0, description="Big expense", category=LedgerCategory.EXPENSE)
    assert ledger.get_balance() == -15.0


def test_record_ai_cost(ledger):
    ledger.record(amount=50.0, description="Capital", category=LedgerCategory.INCOME)
    entry = ledger.record_ai_cost(amount_usd=0.03, description="CEO classify")
    assert entry.amount == -0.03
    assert entry.category == LedgerCategory.AI_COST
    assert entry.description == "AI: CEO classify"
    assert ledger.get_balance() == pytest.approx(49.97)


def test_ai_cost_always_negative(ledger):
    """record_ai_cost should negate positive amounts."""
    ledger.record(amount=10.0, description="Capital", category=LedgerCategory.INCOME)
    entry = ledger.record_ai_cost(amount_usd=0.05, description="test")
    assert entry.amount < 0


def test_multiple_ai_costs_accumulate(ledger):
    ledger.record(amount=50.0, description="Capital", category=LedgerCategory.INCOME)
    ledger.record_ai_cost(amount_usd=0.03, description="CEO classify")
    ledger.record_ai_cost(amount_usd=0.15, description="CEO revenue plan")
    ledger.record_ai_cost(amount_usd=0.05, description="CTO research")
    assert ledger.get_balance() == pytest.approx(49.77)


def test_get_totals(ledger):
    ledger.record(amount=100.0, description="Capital", category=LedgerCategory.INCOME)
    ledger.record(amount=-20.0, description="Purchase", category=LedgerCategory.EXPENSE)
    ledger.record_ai_cost(amount_usd=0.10, description="Agent call")
    totals = ledger.get_totals()
    assert totals["income"] == 100.0
    assert totals["expense"] == -20.0
    assert totals["ai_cost"] == pytest.approx(-0.10)


def test_get_recent(ledger):
    ledger.record(amount=50.0, description="First", category=LedgerCategory.INCOME)
    ledger.record(amount=-10.0, description="Second", category=LedgerCategory.EXPENSE)
    ledger.record(amount=-5.0, description="Third", category=LedgerCategory.EXPENSE)
    recent = ledger.get_recent(limit=2)
    assert len(recent) == 2
    assert recent[0]["description"] == "Third"
    assert recent[1]["description"] == "Second"


def test_concurrent_writers_keep_running_balance(tmp_path):
    """Two connections writing at once (daemon + CLI) must not lose amounts."""
    import threading

    from kompany.state.database import Database
    from kompany.state.ledger import Ledger
    from kompany.state.models import LedgerCategory

    ledgers = [Ledger(Database(tmp_path)) for _ in range(2)]
    errors: list[Exception] = []

    def write(ledger: Ledger) -> None:
        try:
            for _ in range(150):
                ledger.record(-0.01, "AI: test", LedgerCategory.AI_COST)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(lg,)) for lg in ledgers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    rows = ledgers[0].db.execute(
        "SELECT amount, balance_after FROM ledger ORDER BY id"
    ).fetchall()
    assert len(rows) == 300
    running = 0.0
    for row in rows:
        running += row["amount"]
        assert abs(row["balance_after"] - running) < 1e-9
    assert abs(ledgers[0].get_balance() - (-3.0)) < 1e-6


def test_record_returns_the_stored_balance(tmp_path):
    from kompany.state.database import Database
    from kompany.state.ledger import Ledger
    from kompany.state.models import LedgerCategory

    ledger = Ledger(Database(tmp_path))
    assert ledger.record(50.0, "seed", LedgerCategory.INCOME).balance_after == 50.0
    assert ledger.record(-1.25, "AI: x", LedgerCategory.AI_COST).balance_after == 48.75
    assert ledger.get_balance() == 48.75

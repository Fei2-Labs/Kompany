"""Tests for ``Ledger.recent_burn_rate`` used by the dashboard chip."""

from __future__ import annotations

import pytest

from kompany.state.database import Database
from kompany.state.ledger import Ledger
from kompany.state.models import LedgerCategory


def _ledger(tmp_path) -> Ledger:
    db = Database(tmp_path)
    return Ledger(db)


def test_burn_rate_zero_when_no_expenses(tmp_path):
    led = _ledger(tmp_path)
    led.record(amount=100.0, description="seed", category=LedgerCategory.INCOME)
    assert led.recent_burn_rate(window_hours=1) == 0.0


def test_burn_rate_counts_recent_expenses(tmp_path):
    led = _ledger(tmp_path)
    led.record(amount=100.0, description="seed", category=LedgerCategory.INCOME)
    led.record_ai_cost(amount_usd=0.50, description="r1")
    led.record_ai_cost(amount_usd=0.30, description="r2")
    # Window of 1 hour → 0.80 USD / 1 h = 0.80 USD/h
    burn = led.recent_burn_rate(window_hours=1)
    assert burn == pytest.approx(0.80, rel=1e-3)


def test_burn_rate_window_division(tmp_path):
    led = _ledger(tmp_path)
    led.record(amount=100.0, description="seed", category=LedgerCategory.INCOME)
    led.record_ai_cost(amount_usd=2.0, description="big")
    # Same expenses over 4h window → 0.5 USD/h
    burn = led.recent_burn_rate(window_hours=4)
    assert burn == pytest.approx(0.5, rel=1e-3)


def test_burn_rate_invalid_window(tmp_path):
    led = _ledger(tmp_path)
    with pytest.raises(ValueError):
        led.recent_burn_rate(window_hours=0)


def test_one_off_expenses_are_not_a_rate(tmp_path):
    led = _ledger(tmp_path)
    for n in range(5):
        led.record(amount=-90.0, description=f"old invoice {n}", category=LedgerCategory.EXPENSE)
    assert led.recent_burn_rate() == 0.0
    led.record_ai_cost(amount_usd=2.4, description="r1")
    assert led.recent_burn_rate() == pytest.approx(0.1)


def test_monthly_subscription_is_spread_over_the_month(tmp_path):
    led = _ledger(tmp_path)
    led.record(amount=-72.0, description="plan", category=LedgerCategory.SUBSCRIPTION_FEE)
    assert led.recent_burn_rate() == pytest.approx(0.1)


@pytest.mark.parametrize("owed_to_founder", [False, True])
def test_paid_expenses_are_one_off_not_a_rate(tmp_path, owed_to_founder):
    """Receipts booked through the paid-expense path (#183) are not projected."""
    led = _ledger(tmp_path)
    led.record(amount=100.0, description="seed", category=LedgerCategory.INCOME)
    led.book_paid_expense("p1", "r-now", 400.0, "tools", "founder", owed_to_founder=owed_to_founder)
    led.book_paid_expense(
        "p1", "r-old", 300.0, "hosting", "founder",
        owed_to_founder=owed_to_founder, timestamp="2026-01-02 09:00:00",
    )
    assert led.recent_burn_rate() == 0.0
    led.record_ai_cost(amount_usd=2.4, description="r1")
    assert led.recent_burn_rate() == pytest.approx(0.1)

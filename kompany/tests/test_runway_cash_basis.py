"""Runway alert cash basis (#213): explicit cash on hand vs ledger balance.

The ledger running balance is bookkeeping and may be negative while the bank
still has cash, or positive without proving cash is available. Runway reads
only the explicit cash figure; with no figure set it skips the scan instead
of raising a false cash-shortage alert. Invented data only.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from kompany.core.engine import KompanyEngine
from kompany.core.watchdog import KIND_RUNWAY_ALERT, Watchdog
from kompany.state.audit import AuditLog
from kompany.state.database import Database
from kompany.state.health_events import HealthEvents
from kompany.state.models import LedgerCategory
from kompany.state.projects import Projects
from kompany.state.targets import CompanyTargets


def _future(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    return KompanyEngine()


def _set_deadline(engine, days: int = 30) -> None:
    engine.set_targets(
        CompanyTargets(revenue_target=1000.0, deadline=_future(days), source="founder")
    )


def _burn(engine, amount: float, description: str = "simulated AI burn") -> None:
    engine.ledger.record(
        amount=-abs(amount),
        description=description,
        category=LedgerCategory.AI_COST,
        approved_by="auto",
    )


def _runway_alerts(engine):
    return engine.health_events.list(kind=KIND_RUNWAY_ALERT)


def test_negative_ledger_with_positive_cash_does_not_alert(engine) -> None:
    """Ledger negative, explicit cash above projected burn -> no runway_alert."""
    engine.initialize_company("Example Co", 1000.0)
    _burn(engine, 2400.0)  # ledger balance -1400, burn 100/hour
    assert engine.ledger.get_balance() < 0
    engine.set_cash_balance(100_000.0)
    _set_deadline(engine, 30)  # projected burn ~72,000 < 100,000 cash

    snapshot = engine._runway_snapshot()
    assert snapshot is not None
    assert snapshot["ledger_balance"] == pytest.approx(-1400.0)
    assert snapshot["cash"] == pytest.approx(100_000.0)
    assert snapshot["cash_basis"] == "cash"
    assert engine.watchdog._scan_runway() is None
    assert _runway_alerts(engine) == []


def test_positive_ledger_with_zero_cash_alerts(engine) -> None:
    """Positive ledger does not prove cash: explicit zero cash alerts."""
    engine.initialize_company("Example Co", 1000.0)
    _burn(engine, 240.0)  # ledger +760, burn 10/hour
    assert engine.ledger.get_balance() > 0
    engine.set_cash_balance(0.0)
    _set_deadline(engine, 30)  # projected burn ~7,200 > 0 cash

    event = engine.watchdog._scan_runway()
    assert event is not None
    assert event["kind"] == KIND_RUNWAY_ALERT
    detail = event["detail"]
    assert detail["cash"] == 0.0
    assert detail["cash_basis"] == "cash"
    assert detail["ledger_balance"] == pytest.approx(760.0)
    assert detail["projected_burn"] > 0


def test_explicit_cash_below_projected_burn_alerts(engine) -> None:
    """Explicit cash below projected burn fires the alert with its basis."""
    engine.initialize_company("Example Co", 1000.0)
    _burn(engine, 240.0)  # ledger +760, burn 10/hour
    engine.set_cash_balance(50.0)
    _set_deadline(engine, 30)

    event = engine.watchdog._scan_runway()
    assert event is not None
    assert event["kind"] == KIND_RUNWAY_ALERT
    assert event["detail"]["cash"] == pytest.approx(50.0)
    assert event["detail"]["cash_basis"] == "cash"
    assert event["detail"]["ledger_balance"] == pytest.approx(760.0)


def test_missing_cash_source_skips_scan_and_marks_unknown(engine) -> None:
    """No cash source configured -> no false alert; snapshot says unknown."""
    engine.initialize_company("Example Co", 1000.0)
    _burn(engine, 2400.0)  # ledger -1400, burn 100/hour
    _set_deadline(engine, 30)

    snapshot = engine._runway_snapshot()
    assert snapshot is not None
    assert snapshot["cash"] is None
    assert snapshot["cash_basis"] == "unknown"
    assert snapshot["ledger_balance"] == pytest.approx(-1400.0)
    assert engine.watchdog._scan_runway() is None
    assert _runway_alerts(engine) == []


def test_existing_open_alert_not_duplicated(engine) -> None:
    """Existing behaviour preserved: one open alert, not one per tick."""
    engine.initialize_company("Example Co", 1000.0)
    _burn(engine, 240.0)
    engine.set_cash_balance(10.0)
    _set_deadline(engine, 30)

    first = engine.watchdog._scan_runway()
    second = engine.watchdog._scan_runway()
    assert first is not None
    assert second is None
    opens = engine.health_events.list(kind=KIND_RUNWAY_ALERT, status="open")
    assert len(opens) == 1


def test_legacy_cash_only_provider_still_alerts(tmp_path) -> None:
    """Backward compatibility: a provider with only ``cash`` keeps old behaviour."""
    db = Database(tmp_path)
    watchdog = Watchdog(
        health_events=HealthEvents(db),
        projects=Projects(db),
        audit=AuditLog(db),
        scan_interval_seconds=1,
        stale_threshold_seconds=600,
        runway_provider=lambda: {
            "cash": 100.0,
            "burn_rate": 10.0,
            "deadline": _future(30),
        },
    )
    event = watchdog._scan_runway()
    assert event is not None
    assert event["kind"] == KIND_RUNWAY_ALERT
    assert event["detail"]["cash"] == pytest.approx(100.0)
    assert event["detail"]["cash_basis"] == "cash"
    assert "ledger_balance" not in event["detail"]


def test_provider_unknown_basis_with_numeric_cash_is_skipped(tmp_path) -> None:
    """An explicit ``unknown`` basis never alerts, even with a numeric cash value."""
    db = Database(tmp_path)
    watchdog = Watchdog(
        health_events=HealthEvents(db),
        projects=Projects(db),
        audit=AuditLog(db),
        scan_interval_seconds=1,
        stale_threshold_seconds=600,
        runway_provider=lambda: {
            "cash": 0.0,
            "cash_basis": "unknown",
            "burn_rate": 10.0,
            "deadline": _future(30),
        },
    )
    assert watchdog._scan_runway() is None

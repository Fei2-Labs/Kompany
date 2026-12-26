"""Tests for ``Watchdog._scan_runway`` + the engine's runway snapshot.

Mission-targets task 05-19. Covers:

* No deadline / zero burn → no alert.
* Projected burn > cash and no open alert → write ``runway_alert``.
* Existing open ``runway_alert`` is *not* duplicated.
* Past deadline → no alert (v1 stays scoped to "running out of runway").
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from kompany.core.watchdog import KIND_RUNWAY_ALERT, Watchdog
from kompany.state.audit import AuditLog
from kompany.state.database import Database
from kompany.state.health_events import HealthEvents
from kompany.state.projects import Projects


@pytest.fixture
def world(tmp_path):
    db = Database(tmp_path)
    health = HealthEvents(db)
    projects = Projects(db)
    audit = AuditLog(db)
    return {
        "db": db,
        "health": health,
        "projects": projects,
        "audit": audit,
    }


def _make_watchdog(world, provider) -> Watchdog:
    return Watchdog(
        health_events=world["health"],
        projects=world["projects"],
        audit=world["audit"],
        scan_interval_seconds=1,
        stale_threshold_seconds=600,
        runway_provider=provider,
    )


def _future(days: int) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(days=days)
    ).isoformat()


def _past(days: int) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(days=days)
    ).isoformat()


def test_scan_runway_no_provider_returns_none(world) -> None:
    """No provider wired → silent no-op."""
    w = _make_watchdog(world, provider=None)
    assert w._scan_runway() is None
    assert world["health"].list(kind=KIND_RUNWAY_ALERT) == []


def test_scan_runway_skips_when_no_deadline(world) -> None:
    w = _make_watchdog(
        world,
        provider=lambda: {
            "cash": 500.0,
            "burn_rate": 100.0,
            "deadline": None,
        },
    )
    assert w._scan_runway() is None


def test_scan_runway_skips_when_burn_rate_zero(world) -> None:
    w = _make_watchdog(
        world,
        provider=lambda: {
            "cash": 5000.0,
            "burn_rate": 0.0,
            "deadline": _future(30),
        },
    )
    assert w._scan_runway() is None


def test_scan_runway_writes_alert_when_projected_burn_exceeds_cash(world) -> None:
    """Burn of $10/h * 24h * 30days = $7200 → exceeds $5k cash → alert fires."""
    w = _make_watchdog(
        world,
        provider=lambda: {
            "cash": 5000.0,
            "burn_rate": 10.0,
            "deadline": _future(30),
            "targets": {"revenue_target": 10000.0},
        },
    )
    event = w._scan_runway()
    assert event is not None
    assert event["kind"] == KIND_RUNWAY_ALERT
    assert event["status"] == "open"
    # Detail carries the math + a snapshot of the targets.
    detail = event["detail"]
    assert detail["cash"] == 5000.0
    assert detail["burn_rate_per_hour"] == 10.0
    assert "projected_burn" in detail
    assert detail["targets"]["revenue_target"] == 10000.0


def test_scan_runway_does_not_duplicate_open_alert(world) -> None:
    """Two consecutive ticks with the same provider snapshot yield one alert."""
    snapshot = {
        "cash": 1000.0,
        "burn_rate": 50.0,
        "deadline": _future(30),
    }
    w = _make_watchdog(world, provider=lambda: snapshot)
    first = w._scan_runway()
    second = w._scan_runway()
    assert first is not None
    assert second is None
    opens = world["health"].list(kind=KIND_RUNWAY_ALERT, status="open")
    assert len(opens) == 1


def test_scan_runway_skips_past_deadline(world) -> None:
    """A deadline already in the past produces no alert."""
    w = _make_watchdog(
        world,
        provider=lambda: {
            "cash": 100.0,
            "burn_rate": 100.0,
            "deadline": _past(1),
        },
    )
    assert w._scan_runway() is None


def test_scan_runway_handles_provider_exception(world) -> None:
    """A raising provider must not crash the watchdog."""
    def boom() -> dict[str, Any]:
        raise RuntimeError("ledger offline")

    w = _make_watchdog(world, provider=boom)
    # Should silently swallow + return None.
    assert w._scan_runway() is None


def test_record_runway_alert_writes_event(world) -> None:
    w = _make_watchdog(world, provider=None)
    event = w.record_runway_alert(detail={"reason": "manual"})
    assert event["kind"] == KIND_RUNWAY_ALERT
    assert event["status"] == "open"


# ---------------------------------------------------------------------------
# Engine integration — _runway_snapshot reads agreed targets
# ---------------------------------------------------------------------------


def test_engine_runway_snapshot_uses_agreed_targets(tmp_path, monkeypatch):
    """``engine._runway_snapshot`` reads the authoritative (``agreed > founder``)
    target so the alert tracks the post-review version, not the founder's raw input."""
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path))
    from kompany.core.engine import KompanyEngine
    from kompany.state.targets import CompanyTargets

    engine = KompanyEngine()
    engine.apply_template(
        "saas-startup",
        override_deadline="2099-01-01",
    )
    snapshot = engine._runway_snapshot()
    assert snapshot is not None
    assert snapshot["deadline"] is not None

    # Now write an agreed snapshot — the new value must take over.
    engine.set_targets(
        CompanyTargets(
            initial_budget=5000.0,
            revenue_target=7000.0,
            deadline="2098-01-01",
            source="agreed",
        )
    )
    snapshot2 = engine._runway_snapshot()
    assert snapshot2 is not None
    assert snapshot2["targets"]["revenue_target"] == 7000.0
    assert snapshot2["deadline"].startswith("2098-01-01")


def test_engine_runway_snapshot_without_deadline_says_so(tmp_path, monkeypatch):
    """No deadline is a reading, not a failed read: the snapshot says ``deadline=None``."""
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path))
    from kompany.core.engine import KompanyEngine

    engine = KompanyEngine()
    # apply blank — no manifest deadline.
    engine.apply_template("blank")
    snapshot = engine._runway_snapshot()
    assert snapshot is not None
    assert snapshot["deadline"] is None


def test_alert_closes_when_the_projection_fits_the_cash_again(world) -> None:
    snapshot = {"cash": 100.0, "burn_rate": 10.0, "deadline": _future(30)}
    w = _make_watchdog(world, provider=lambda: snapshot)
    event = w._scan_runway()
    snapshot["burn_rate"] = 0.01
    assert w._scan_runway() is None
    closed = world["health"].get(event["id"])
    assert (closed["status"], closed["resolved_by"]) == ("resolved", "system")


@pytest.mark.parametrize("change", [{"burn_rate": 0.0}, {"deadline": None}, {"deadline": _past(1)}])
def test_alert_closes_when_there_is_nothing_left_to_project(world, change) -> None:
    snapshot = {"cash": 100.0, "burn_rate": 10.0, "deadline": _future(30)}
    w = _make_watchdog(world, provider=lambda: snapshot)
    w._scan_runway()
    snapshot.update(change)
    assert w._scan_runway() is None
    assert world["health"].list(kind=KIND_RUNWAY_ALERT, status="open") == []


def test_new_deadline_replaces_the_old_alert(world) -> None:
    snapshot = {"cash": 100.0, "burn_rate": 10.0, "deadline": _future(30)}
    w = _make_watchdog(world, provider=lambda: snapshot)
    old = w._scan_runway()
    snapshot["deadline"] = _future(60)
    new = w._scan_runway()
    assert [e["id"] for e in world["health"].list(kind=KIND_RUNWAY_ALERT, status="open")] == [new["id"]]
    assert world["health"].get(old["id"])["status"] == "resolved"


def test_unreadable_numbers_leave_an_open_alert_alone(world) -> None:
    snapshot = {"cash": 100.0, "burn_rate": 10.0, "deadline": _future(30)}
    answers = iter([snapshot, None])
    w = _make_watchdog(world, provider=lambda: next(answers))
    event = w._scan_runway()
    assert w._scan_runway() is None
    assert world["health"].get(event["id"])["status"] == "open"


def test_closing_the_runway_alert_leaves_other_alerts_open(world) -> None:
    snapshot = {"cash": 100.0, "burn_rate": 10.0, "deadline": _future(30)}
    w = _make_watchdog(world, provider=lambda: snapshot)
    other = w.record_glossary_drift(episode_id=None, drifts=[])
    w._scan_runway()
    snapshot["burn_rate"] = 0.0
    w._scan_runway()
    assert world["health"].get(other["id"])["status"] == "open"


def test_recurring_overspend_still_alerts_beside_one_off_costs(tmp_path, monkeypatch) -> None:
    """The real ledger, snapshot and scan together: invoices alone stay quiet, AI overspend does not."""
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path))
    from kompany.core.engine import KompanyEngine
    from kompany.state.ledger import LedgerCategory

    engine = KompanyEngine()
    engine.apply_template("saas-startup", override_deadline=_future(30)[:10])
    cash = engine.ledger.get_balance()
    for n in range(3):
        engine.ledger.record(amount=-cash / 10, description=f"old invoice {n}", category=LedgerCategory.EXPENSE)
    assert engine.watchdog._scan_runway() is None
    engine.ledger.record_ai_cost(amount_usd=cash / 10, description="busy day")
    assert engine.watchdog._scan_runway()["kind"] == KIND_RUNWAY_ALERT


def test_engine_runway_snapshot_none_when_the_ledger_cannot_be_read(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path))
    from kompany.core.engine import KompanyEngine

    engine = KompanyEngine()
    engine.apply_template("saas-startup", override_deadline="2099-01-01")

    def broken(**_: Any) -> float:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(engine.ledger, "recent_burn_rate", broken)
    assert engine._runway_snapshot() is None


def _engine_with_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    from kompany.core.engine import KompanyEngine
    from kompany.state.models import Project, ProjectType

    engine = KompanyEngine()
    engine.apply_template("saas-startup", override_deadline=_future(30)[:10])
    engine.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    return engine


@pytest.mark.parametrize("paid_by_founder", [False, True])
def test_approved_paid_expenses_do_not_open_the_alert(tmp_path, monkeypatch, paid_by_founder) -> None:
    """Already-paid expenses (#183) go through approval into the ledger, then the scan.

    Even when they take the balance below zero they are not a daily cost, so
    the alert stays closed until a recurring cost appears.
    """
    engine = _engine_with_deadline(tmp_path, monkeypatch)
    cash = engine.ledger.get_balance()
    for n in range(3):
        approval = engine.request_paid_expense(
            "p1", cash / 2, f"invoice {n}", f"r{n}", paid_by_founder=paid_by_founder
        )["approval_id"]
        assert engine.approve_request(approval)["effect"]["status"] == "booked"
    snapshot = engine._runway_snapshot()
    assert snapshot["burn_rate"] == 0.0
    engine.watchdog.scan_once()
    assert engine.health_events.list(kind=KIND_RUNWAY_ALERT, status="open") == []

    engine.ledger.record_ai_cost(amount_usd=max(cash, 1.0) / 10, description="busy day")
    engine.watchdog.scan_once()
    assert len(engine.health_events.list(kind=KIND_RUNWAY_ALERT, status="open")) == 1


async def test_scanner_opens_and_closes_the_alert_beside_a_running_tick(tmp_path, monkeypatch) -> None:
    """The tick runs in a worker thread (#191); the scanner loop stays on the event loop.

    While one tick is still running, the scanner sees the cost it booked and
    opens the alert, then sees the income it booked and closes it.
    """
    import asyncio
    import threading
    import time

    from kompany.core.ticker import Ticker
    from kompany.state.daemon_ticks import DaemonTickStore
    from kompany.state.ledger import LedgerCategory

    from tests.test_ticker import FakeHub

    engine = _engine_with_deadline(tmp_path, monkeypatch)
    cash = engine.ledger.get_balance()
    open_alerts = lambda: engine.health_events.list(kind=KIND_RUNWAY_ALERT, status="open")  # noqa: E731
    seen = threading.Event()

    def wait_for(condition) -> None:
        deadline = time.monotonic() + 5
        while not condition():
            assert time.monotonic() < deadline, "the scanner did not run during the tick"
            time.sleep(0.01)

    def tick() -> None:
        engine.ledger.record_ai_cost(amount_usd=max(cash, 1.0) / 10, description="busy day")
        wait_for(lambda: len(open_alerts()) == 1)
        engine.ledger.record(amount=1_000_000.0, description="funding", category=LedgerCategory.INCOME)
        wait_for(lambda: open_alerts() == [])
        seen.set()

    ticker = Ticker(engine=engine, ticks=DaemonTickStore(engine.db), hub=FakeHub())
    ticker.tick_once = tick
    engine.watchdog.scan_interval_seconds = 0.01
    engine.watchdog.start()
    try:
        await asyncio.wait_for(ticker._tick_in_thread(), timeout=10)
    finally:
        await engine.watchdog.stop()
    assert seen.is_set()
    closed = engine.health_events.list(kind=KIND_RUNWAY_ALERT, status="resolved")
    assert [e["resolved_by"] for e in closed] == ["system"]


def test_clearing_the_deadline_closes_the_alert_on_the_real_engine(tmp_path, monkeypatch) -> None:
    """Real engine, real SQLite file: open the alert, clear the deadline, scan again."""
    from kompany.state.targets import CompanyTargets

    engine = _engine_with_deadline(tmp_path, monkeypatch)
    cash = engine.ledger.get_balance()
    engine.ledger.record_ai_cost(amount_usd=max(cash, 1.0) / 10, description="busy day")
    engine.watchdog.scan_once()
    [alert] = engine.health_events.list(kind=KIND_RUNWAY_ALERT, status="open")

    current = engine.get_targets()
    engine.set_targets(current.model_copy(update={"deadline": None, "source": "agreed"}))
    assert engine.get_targets().deadline is None
    engine.watchdog.scan_once()

    assert engine.health_events.list(kind=KIND_RUNWAY_ALERT, status="open") == []
    closed = engine.health_events.get(alert["id"])
    assert (closed["status"], closed["resolved_by"]) == ("resolved", "system")


def test_two_monthly_fees_in_thirty_days_are_one_monthly_cost(tmp_path, monkeypatch) -> None:
    """The fee is booked per calendar month, so two bookings can sit inside 30 days.

    72 USD a month is 0.10 USD/h. With 100 USD left and about 30 days to go
    that fits, so no alert. Summing both bookings would read 0.20 USD/h and
    open one.
    """
    from kompany.state.ledger import LedgerCategory

    engine = _engine_with_deadline(tmp_path, monkeypatch)
    last_month = (datetime.now(timezone.utc) - timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S")
    engine.ledger.record(
        amount=-72.0, description="Subscription fee: last month",
        category=LedgerCategory.SUBSCRIPTION_FEE, timestamp=last_month,
    )
    engine.ledger.record(
        amount=-72.0, description="Subscription fee: this month", category=LedgerCategory.SUBSCRIPTION_FEE,
    )
    engine.ledger.record(
        amount=100.0 - engine.ledger.get_balance(), description="top up to 100", category=LedgerCategory.INCOME,
    )
    snapshot = engine._runway_snapshot()
    assert snapshot["cash"] == pytest.approx(100.0)
    assert snapshot["burn_rate"] == pytest.approx(0.1)
    engine.watchdog.scan_once()
    assert engine.health_events.list(kind=KIND_RUNWAY_ALERT, status="open") == []


def test_runway_snapshot_reads_balance_and_rate_together(tmp_path, monkeypatch) -> None:
    """A tick thread writing between the balance and the rate read must wait.

    The write lands after the snapshot, so the snapshot pairs the balance and
    the rate from the same moment, and the next snapshot sees both changed.
    """
    import threading

    engine = _engine_with_deadline(tmp_path, monkeypatch)
    cash = engine.ledger.get_balance()
    real_balance = engine.ledger.get_balance
    writer: list[threading.Thread] = []

    def balance_then_tick_writes() -> float:
        value = real_balance()
        if not writer:
            thread = threading.Thread(
                target=engine.ledger.record_ai_cost, kwargs={"amount_usd": 24.0, "description": "tick"}
            )
            writer.append(thread)
            thread.start()
            thread.join(timeout=0.5)  # long enough to land if nothing stopped it
            assert thread.is_alive(), "the tick wrote in the middle of the snapshot"
        return value

    monkeypatch.setattr(engine.ledger, "get_balance", balance_then_tick_writes)
    first = engine._runway_snapshot()
    writer[0].join(timeout=5)
    assert not writer[0].is_alive()
    assert (first["cash"], first["burn_rate"]) == (pytest.approx(cash), 0.0)
    second = engine._runway_snapshot()
    assert (second["cash"], second["burn_rate"]) == (pytest.approx(cash - 24.0), pytest.approx(1.0))

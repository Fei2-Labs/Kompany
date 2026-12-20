"""Scheduled workflow triggers run by the ticker (issue #164)."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from kompany.config.settings import KompanySettings
from kompany.core.scheduled_workflows import CronSpec, run_due_workflow
from kompany.core.ticker import Ticker
from kompany.state.daemon_ticks import DaemonTickStore
from kompany.state.database import Database

STHLM = ZoneInfo("Europe/Stockholm")


class FakeEngine:
    def __init__(self, tmp_path, entries):
        self.db = Database(tmp_path)
        self.settings = SimpleNamespace(data_dir=tmp_path, scheduled_workflows=entries)
        self.runs: list[tuple] = []
        self.fail = False

    def run_workflow(self, workflow_id, inputs=None, *, project_id=None):
        self.runs.append((workflow_id, dict(inputs or {}), project_id))
        if self.fail:
            raise RuntimeError("boom")
        return {"status": "completed"}


DAILY = {
    "workflow_id": "x-ops-self-update",
    "cron": "0 6 * * *",
    "timezone": "Europe/Stockholm",
    "project_id": "xg671610",
    "inputs": {"account_a_project": "xg671610"},
}


def _at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=STHLM)


def test_cron_latest_slot_daily_and_weekly():
    daily = CronSpec("0 6 * * *")
    assert daily.latest_at_or_before(_at(20, 6, 4)) == _at(20, 6, 0)
    assert daily.latest_at_or_before(_at(20, 5, 59)) == _at(19, 6, 0)
    # 2026-12-21 is a Monday (cron day-of-week 1); 7 and 0 are both Sunday.
    weekly = CronSpec("30 9 * * 1")
    assert weekly.latest_at_or_before(_at(20, 12)) == _at(14, 9, 30)
    assert CronSpec("0 9 * * 7").latest_at_or_before(_at(20, 12)) == _at(20, 9)
    assert CronSpec("*/15 8-9 * * *").latest_at_or_before(_at(20, 9, 50)) == _at(20, 9, 45)


@pytest.mark.parametrize("expr", ["0 6 * *", "60 * * * *", "0 6 32 * *", "x * * * *"])
def test_cron_rejects_bad_expressions(expr):
    with pytest.raises(ValueError):
        CronSpec(expr)


def test_first_sight_baselines_then_fires_once_per_slot(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    # First sight after today's slot: baseline only, no run.
    assert run_due_workflow(engine, _at(19, 7)) == []
    assert engine.runs == []
    # Next slot reached: runs once with the configured inputs and project.
    assert run_due_workflow(engine, _at(20, 6, 3)) == [
        "scheduled_workflow_ran:x-ops-self-update:completed"
    ]
    assert engine.runs == [("x-ops-self-update", {"account_a_project": "xg671610"}, "xg671610")]
    # Later ticks in the same day do not re-fire.
    assert run_due_workflow(engine, _at(20, 6, 8)) == []
    assert run_due_workflow(engine, _at(20, 23)) == []
    assert len(engine.runs) == 1


def test_missed_slots_catch_up_once(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    run_due_workflow(engine, _at(15, 7))
    # Daemon down for several days: one catch-up run, not one per day.
    run_due_workflow(engine, _at(19, 12))
    run_due_workflow(engine, _at(19, 12, 5))
    assert len(engine.runs) == 1


def test_failed_run_is_reported_and_not_retried_until_next_slot(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    engine.fail = True
    run_due_workflow(engine, _at(19, 7))
    assert run_due_workflow(engine, _at(20, 6, 1)) == [
        "scheduled_workflow_failed:x-ops-self-update:RuntimeError"
    ]
    assert run_due_workflow(engine, _at(20, 6, 6)) == []
    assert len(engine.runs) == 1


def test_one_run_per_tick_and_bad_or_disabled_entries_skipped(tmp_path):
    entries = [
        {"workflow_id": "off", "cron": "0 6 * * *", "enabled": False},
        {"workflow_id": "broken", "cron": "nope"},
        {"workflow_id": "a", "cron": "0 6 * * *"},
        {"workflow_id": "b", "cron": "0 6 * * *"},
    ]
    engine = FakeEngine(tmp_path, entries)
    run_due_workflow(engine, _at(19, 7))
    first = run_due_workflow(engine, _at(20, 6, 1))
    assert first == ["scheduled_workflow_invalid:broken:", "scheduled_workflow_ran:a:completed"]
    second = run_due_workflow(engine, _at(20, 6, 6))
    assert second[-1] == "scheduled_workflow_ran:b:completed"
    assert [r[0] for r in engine.runs] == ["a", "b"]


def test_ticker_action_respects_auto_execute(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    ticks = DaemonTickStore(engine.db)
    hub = SimpleNamespace(publish=lambda *a, **k: None)
    assert "scheduled_workflows" in [n for n, _ in Ticker(engine, ticks, hub=hub).actions]
    off = Ticker(engine, ticks, auto_execute=False, hub=hub)
    assert off._action_scheduled_workflows() == []
    on = Ticker(engine, ticks, hub=hub)
    on._action_scheduled_workflows()  # first sight: baseline only
    assert engine.runs == []


def test_settings_load_scheduled_workflows_from_yaml(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path))
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "scheduled_workflows:\n"
        "  - workflow_id: x-ops-self-update\n"
        "    cron: '0 6 * * *'\n"
    )
    settings = KompanySettings.load(str(cfg))
    assert settings.scheduled_workflows == [
        {"workflow_id": "x-ops-self-update", "cron": "0 6 * * *"}
    ]

"""Scheduled workflow triggers run by the ticker (issue #164).

Every decision documented in ``kompany/core/scheduled_workflows.py`` and
``kompany/core/cron.py`` has a test here. All state is in ``tmp_path``.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from kompany.config.settings import KompanySettings
from kompany.core import scheduled_workflows as sw
from kompany.core.cron import CronError, CronSpec
from kompany.core.scheduled_workflows import (
    WorkflowScheduler,
    describe_schedules,
    parse_schedule,
    parse_schedules,
)
from kompany.core.ticker import Ticker
from kompany.state.daemon_ticks import DaemonTickStore
from kompany.state.database import Database
from kompany.core.approval_identity import Actor

STHLM = ZoneInfo("Europe/Stockholm")
KNOWN = {
    "x-ops-self-update": frozenset({"account_a_project", "account_b_project", "today"}),
    "a": frozenset(),
    "b": frozenset(),
    "c": frozenset(),
}


_REAL_KNOWN_WORKFLOWS = sw.known_workflows


@pytest.fixture(autouse=True)
def _known_workflows(monkeypatch):
    monkeypatch.setattr(sw, "known_workflows", lambda: dict(KNOWN))


class FakeEngine:
    """Just what the scheduler touches: settings, db, run_workflow, audit."""

    def __init__(self, tmp_path, entries, db=None):
        self.db = db or Database(tmp_path)
        self.settings = SimpleNamespace(data_dir=tmp_path, scheduled_workflows=entries)
        self.runs: list[dict] = []
        self.audits: list[tuple[str, dict]] = []
        self.audit = SimpleNamespace(record=lambda e, a, detail=None, **k: self.audits.append((e, detail)))
        self.fail: set[str] = set()
        self.result: dict = {"status": "completed"}
        self.gate: threading.Event | None = None
        self._runs_lock = threading.Lock()

    def run_workflow(self, workflow_id, inputs=None, *, project_id=None, trigger=None):
        with self._runs_lock:
            self.runs.append({"workflow_id": workflow_id, "inputs": inputs,
                              "project_id": project_id, "trigger": trigger})
        if self.gate is not None:
            assert self.gate.wait(10)
        if workflow_id in self.fail:
            raise RuntimeError("boom")
        return {"run_id": f"run-{len(self.runs)}", **self.result}


def sync_scheduler(engine, tick=300):
    """Scheduler whose runs execute inline (deterministic)."""
    holder = {}

    def spawn(schedule, occurrence, trigger):
        holder["s"].run_claimed(schedule, occurrence, trigger)
        return None

    holder["s"] = WorkflowScheduler(engine, tick, spawn=spawn)
    return holder["s"]


DAILY = {
    "id": "x-ops-daily",
    "workflow_id": "x-ops-self-update",
    "cron": "0 6 * * *",
    "timezone": "Europe/Stockholm",
    "project_id": "project-a",
    "inputs": {"account_a_project": "project-a"},
}


def at(day, hour, minute=0, second=0, month=12, year=2026):
    return datetime(year, month, day, hour, minute, second, tzinfo=STHLM)


def rows(engine, schedule_id=None):
    sql = "SELECT * FROM scheduled_workflow_runs"
    params: tuple = ()
    if schedule_id:
        sql += " WHERE schedule_id = ?"
        params = (schedule_id,)
    return [dict(r) for r in engine.db.execute(sql + " ORDER BY occurrence_utc", params).fetchall()]


def occurrences(cron, start, hours, tz=STHLM):
    spec, t, out = CronSpec(cron), start.astimezone(UTC), []
    end = t + timedelta(hours=hours)  # elapsed hours, not wall-clock hours
    while t < end:
        if spec.is_occurrence(t, tz):
            out.append(t.astimezone(tz).strftime("%H:%M%Z"))
        t += timedelta(minutes=1)
    return out


# ---------------------------------------------------------------------------
# Cron parsing and time zones
# ---------------------------------------------------------------------------


def test_cron_latest_occurrence_daily_weekly_steps():
    floor = at(1, 0)
    daily = CronSpec("0 6 * * *")
    assert daily.latest(at(20, 6, 4), STHLM, floor) == at(20, 6).astimezone(UTC)
    assert daily.latest(at(20, 5, 59), STHLM, floor) == at(19, 6).astimezone(UTC)
    # 2026-12-21 is a Monday (cron day-of-week 1); 7 and 0 are both Sunday.
    assert CronSpec("30 9 * * 1").latest(at(20, 12), STHLM, floor) == at(14, 9, 30).astimezone(UTC)
    assert CronSpec("0 9 * * 7").latest(at(20, 12), STHLM, floor) == at(20, 9).astimezone(UTC)
    assert CronSpec("0 9 * * 0").latest(at(20, 12), STHLM, floor) == at(20, 9).astimezone(UTC)
    assert CronSpec("*/15 8-9 * * *").latest(at(20, 9, 50), STHLM, floor) == at(20, 9, 45).astimezone(UTC)
    # Day-of-month OR day-of-week when both are restricted (classic cron).
    # A stepped wildcard is still a wildcard for that rule (Vixie cron):
    # "*/1" day-of-month with Monday is Mondays only, not every day.
    assert CronSpec("0 6 */1 * 1").latest(at(22, 12), STHLM, floor) == at(21, 6).astimezone(UTC)
    assert CronSpec("0 6 * * */1").latest(at(22, 12), STHLM, floor) == at(22, 6).astimezone(UTC)
    # "*/2" (odd days) AND Monday: Mondays are the 7th, 14th, 21st; the 14th is even.
    assert CronSpec("0 6 */2 * 1").latest(at(20, 12), STHLM, floor) == at(7, 6).astimezone(UTC)
    either = CronSpec("0 6 15 * 1")
    assert either.latest(at(16, 12), STHLM, floor) == at(15, 6).astimezone(UTC)
    assert either.latest(at(22, 12), STHLM, floor) == at(21, 6).astimezone(UTC)
    assert daily.next_after(at(20, 6), STHLM, timedelta(days=2)) == at(21, 6).astimezone(UTC)


@pytest.mark.parametrize("expr", [
    "0 6 * *", "0 6 * * * *", "", "60 * * * *", "0 24 * * *", "0 6 32 * *", "0 6 0 * *",
    "0 6 * 13 *", "0 6 * * 8", "x * * * *", "*/0 * * * *", "5-1 * * * *", "1- * * * *",
    "*/x * * * *", "1,,2 * * * *", "MON * * * *", "@daily",
])
def test_cron_rejects_bad_expressions(expr):
    with pytest.raises(CronError):
        CronSpec(expr)


def test_cron_rejects_non_string():
    with pytest.raises(CronError):
        CronSpec(6)  # type: ignore[arg-type]


def test_spring_forward_nonexistent_time_fires_once_after_the_gap():
    # 2027-03-28: Stockholm jumps 02:00 CET -> 03:00 CEST; 02:30 never exists.
    start = datetime(2027, 3, 27, 23, 0, tzinfo=STHLM)
    assert occurrences("30 2 * * *", start, 6) == ["03:00CEST"]
    assert occurrences("*/30 2 * * *", start, 6) == ["03:00CEST"]  # one run, not two
    assert occurrences("0 3 * * *", start, 6) == ["03:00CEST"]  # same instant: one occurrence
    # All-hours crons are elapsed-time schedules: the gap is just skipped.
    assert occurrences("0 * * * *", start, 6) == ["23:00CET", "00:00CET", "01:00CET",
                                                  "03:00CEST", "04:00CEST", "05:00CEST"]
    # The next day is normal again.
    assert occurrences("30 2 * * *", start + timedelta(days=1), 6) == ["02:30CEST"]


def test_fall_back_repeated_time_fires_once_unless_all_hours():
    # 2027-10-31: Stockholm goes 03:00 CEST -> 02:00 CET; 02:00-02:59 twice.
    start = datetime(2027, 10, 31, 0, 0, tzinfo=STHLM)
    assert occurrences("30 2 * * *", start, 5) == ["02:30CEST"]
    assert occurrences("*/30 2 * * *", start, 5) == ["02:00CEST", "02:30CEST"]
    assert occurrences("30 * * * *", start, 5) == ["00:30CEST", "01:30CEST", "02:30CEST",
                                                   "02:30CET", "03:30CET"]


def test_scheduler_runs_daily_schedule_once_across_both_dst_changes(tmp_path):
    entry = {**DAILY, "cron": "30 2 * * *"}
    engine = FakeEngine(tmp_path, [entry])
    sched = sync_scheduler(engine)
    t = datetime(2027, 3, 26, 12, 1, 7, tzinfo=UTC)
    while t < datetime(2027, 3, 30, tzinfo=UTC):
        sched.tick(t)
        t += timedelta(seconds=300)
    t = datetime(2027, 10, 29, 12, 1, 7, tzinfo=UTC)
    while t < datetime(2027, 11, 2, tzinfo=UTC):
        sched.tick(t)
        t += timedelta(seconds=300)
    occs = [r["trigger"]["occurrence"] for r in engine.runs]
    assert occs == [
        "2027-03-27T01:30:00+00:00",  # 02:30 CET
        "2027-03-28T01:00:00+00:00",  # gap day: 03:00 CEST
        "2027-03-29T00:30:00+00:00",  # 02:30 CEST
        "2027-10-29T00:30:00+00:00",  # catch-up: daemon back at 14:01, within one day
        "2027-10-30T00:30:00+00:00",  # 02:30 CEST
        "2027-10-31T00:30:00+00:00",  # repeated day: first pass only
        "2027-11-01T01:30:00+00:00",  # 02:30 CET
    ]


# ---------------------------------------------------------------------------
# Which occurrence fires, never twice
# ---------------------------------------------------------------------------


def test_300s_ticks_never_land_on_the_minute_yet_fire_exactly_once_per_day(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    sched = sync_scheduler(engine)
    # Ticks at hh:m1:37, hh:m6:37 ... never at 06:00:00.
    t = at(18, 12, 1, 37)
    while t < at(22, 12):
        sched.tick(t)
        t += timedelta(seconds=300)
    occs = [r["trigger"]["occurrence"] for r in engine.runs]
    # First sight on the 18th at 12:01 is the baseline; 19th-22nd fire.
    assert occs == [at(d, 6).astimezone(UTC).isoformat() for d in (19, 20, 21, 22)]
    assert engine.runs[0]["inputs"] == {"account_a_project": "project-a"}
    assert engine.runs[0]["project_id"] == "project-a"
    assert engine.runs[0]["trigger"] == {
        "type": "schedule", "schedule_id": "x-ops-daily",
        "occurrence": "2026-12-19T05:00:00+00:00", "cron": "0 6 * * *",
        "timezone": "Europe/Stockholm",
    }
    assert {r["status"] for r in rows(engine)} == {"completed"}
    assert [r["run_id"] for r in rows(engine)] == ["run-1", "run-2", "run-3", "run-4"]


def test_first_sight_waits_for_next_occurrence(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    sched = sync_scheduler(engine)
    assert sched.tick(at(19, 6, 2)) == []  # 06:00 already passed when first seen
    assert engine.runs == []
    assert sched.tick(at(20, 6, 2)) == ["scheduled_workflow_started:x-ops-daily:x-ops-self-update"]


def test_cron_finer_than_tick_is_coalesced_to_latest_occurrence(tmp_path):
    engine = FakeEngine(tmp_path, [{**DAILY, "cron": "* * * * *"}])
    sched = sync_scheduler(engine)
    sched.tick(at(20, 6, 0, 30))
    for i in range(1, 4):
        sched.tick(at(20, 6, 0, 30) + timedelta(seconds=300 * i))
    assert [r["trigger"]["occurrence"][11:16] for r in engine.runs] == ["05:05", "05:10", "05:15"]


def test_restart_does_not_fire_the_same_occurrence_again(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    sync_scheduler(engine).tick(at(19, 7))
    sync_scheduler(engine).tick(at(20, 6, 2))
    # New process: new Database connection, new scheduler, same data dir.
    engine2 = FakeEngine(tmp_path, [DAILY])
    sync_scheduler(engine2).tick(at(20, 6, 7))
    sync_scheduler(engine2).tick(at(20, 12))
    assert len(engine.runs) == 1 and engine2.runs == []


def test_crash_mid_run_is_not_retried_and_is_marked_abandoned(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    sync_scheduler(engine).tick(at(19, 7))
    # A process claims 06:00 and dies before recording an outcome.
    dead = WorkflowScheduler(engine, 300, spawn=lambda *a: None)
    assert dead.tick(at(20, 6, 2)) == ["scheduled_workflow_started:x-ops-daily:x-ops-self-update"]
    assert rows(engine)[0]["status"] == "running"
    restarted = sync_scheduler(FakeEngine(tmp_path, [DAILY]))
    restarted.tick(at(20, 6, 7))  # lease still live: nothing happens
    assert rows(engine)[0]["status"] == "running"
    restarted.tick(at(20, 6, 20))  # lease (900 s) expired: abandoned, not re-run
    assert rows(engine)[0]["status"] == "abandoned"
    assert restarted._engine.runs == []
    restarted.tick(at(21, 6, 2))  # the next occurrence runs normally
    assert len(restarted._engine.runs) == 1


def test_two_tickers_on_one_data_dir_start_each_occurrence_once(tmp_path):
    """Two processes: separate connections to the same SQLite file, ticking
    at the same moment, many times."""
    entries = [{**DAILY, "cron": "*/5 * * * *"}]
    engines = [FakeEngine(tmp_path, entries, db=Database(tmp_path)) for _ in range(2)]
    scheds = [sync_scheduler(e) for e in engines]
    start = at(20, 6, 0, 30)
    for s in scheds:
        s.tick(start)  # baseline
    for i in range(1, 25):
        now = start + timedelta(seconds=300 * i)
        barrier = threading.Barrier(2)

        def go(s, now=now, barrier=barrier):
            barrier.wait()
            s.tick(now)

        threads = [threading.Thread(target=go, args=(s,)) for s in scheds]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    occs = sorted(r["trigger"]["occurrence"] for e in engines for r in e.runs)
    assert len(occs) == 24 and len(set(occs)) == 24


# ---------------------------------------------------------------------------
# Downtime
# ---------------------------------------------------------------------------


def test_downtime_catches_up_once_with_the_latest_occurrence(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    sched = sync_scheduler(engine)
    sched.tick(at(15, 7))
    # Down from the 15th to the 19th at 12:00: one catch-up for the 19th.
    sched.tick(at(19, 12))
    sched.tick(at(19, 12, 5))
    assert [r["trigger"]["occurrence"] for r in engine.runs] == [at(19, 6).astimezone(UTC).isoformat()]


def test_downtime_longer_than_catch_up_window_is_recorded_as_skipped(tmp_path):
    engine = FakeEngine(tmp_path, [{**DAILY, "catch_up_minutes": 60}])
    sched = sync_scheduler(engine)
    sched.tick(at(18, 7))
    actions = sched.tick(at(19, 9))  # 06:00 is three hours old
    assert actions == ["scheduled_workflow_skipped_missed:x-ops-daily:2026-12-19T05:00:00+00:00"]
    assert sched.tick(at(19, 9, 5)) == []  # recorded once
    assert engine.runs == []
    assert rows(engine)[0]["status"] == "skipped_missed"
    assert engine.audits[-1][0] == "scheduled_workflow.skipped"
    sched.tick(at(20, 6, 3))  # next occurrence is normal
    assert len(engine.runs) == 1


def test_catch_up_zero_skips_downtime_but_not_normal_tick_lateness(tmp_path):
    engine = FakeEngine(tmp_path, [{**DAILY, "catch_up_minutes": 0}])
    sched = sync_scheduler(engine)
    sched.tick(at(18, 7))
    sched.tick(at(19, 6, 4, 59))  # almost a full tick late: still runs
    assert len(engine.runs) == 1
    sched.tick(at(20, 6, 30))  # 30 minutes late (downtime): skipped
    assert len(engine.runs) == 1
    assert rows(engine)[-1]["status"] == "skipped_missed"


def test_editing_cron_rebaselines_instead_of_firing_a_past_occurrence(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    sync_scheduler(engine).tick(at(18, 7))
    engine.settings.scheduled_workflows = [{**DAILY, "cron": "0 5 * * *"}]
    sched = sync_scheduler(engine)
    assert sched.tick(at(19, 5, 30)) == []  # 05:00 today predates the edit
    sched.tick(at(20, 5, 2))
    assert len(engine.runs) == 1


# ---------------------------------------------------------------------------
# Overlap, slow and failing runs
# ---------------------------------------------------------------------------


def test_overlap_skips_next_occurrence_while_previous_run_is_going(tmp_path):
    engine = FakeEngine(tmp_path, [{**DAILY, "cron": "*/5 * * * *"}])
    engine.gate = threading.Event()
    sched = WorkflowScheduler(engine, 300)
    sched.tick(at(20, 6, 0, 30))
    assert sched.tick(at(20, 6, 5, 30))[0].startswith("scheduled_workflow_started:")
    actions = sched.tick(at(20, 6, 10, 30))  # first run still blocked
    assert actions == ["scheduled_workflow_skipped_overlap:x-ops-daily:2026-12-20T05:10:00+00:00"]
    engine.gate.set()
    sched.wait_idle()
    assert sched.tick(at(20, 6, 15, 30))[0].startswith("scheduled_workflow_started:")
    sched.wait_idle()
    assert [r["status"] for r in rows(engine)] == ["completed", "skipped_overlap", "completed"]


def test_overlap_is_detected_across_processes_by_live_lease(tmp_path):
    engine = FakeEngine(tmp_path, [{**DAILY, "cron": "*/5 * * * *"}])
    other = WorkflowScheduler(engine, 300, spawn=lambda *a: None)  # holds a run open
    other.tick(at(20, 6, 0, 30))
    other.tick(at(20, 6, 5, 30))
    me = sync_scheduler(FakeEngine(tmp_path, engine.settings.scheduled_workflows))
    assert me.tick(at(20, 6, 10, 30))[0].startswith("scheduled_workflow_skipped_overlap:")
    other.tick(at(20, 6, 15, 30))  # owner alive? its thread is not, so lease is not renewed
    assert me._engine.runs == []


def test_paused_run_waiting_for_approval_counts_as_in_progress(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    engine.result = {"status": "paused", "approval_id": "appr-1", "paused_at": "ship"}
    status = {"value": "none"}  # the card exists once the run pauses
    card = SimpleNamespace(payload={"trigger": {"type": "schedule", "schedule_id": "x-ops-daily"}})
    other = SimpleNamespace(payload={"trigger": {"type": "schedule", "schedule_id": "someone-else"}})
    engine.approvals = SimpleNamespace(
        list_by_status=lambda st: ([card] if st == status["value"] else []) + [other]
    )
    sched = sync_scheduler(engine)
    sched.tick(at(18, 7))
    sched.tick(at(19, 6, 2))
    status["value"] = "pending"
    assert rows(engine)[0]["status"] == "paused"
    assert json.loads(rows(engine)[0]["detail"])["approval_id"] == "appr-1"
    assert sched.tick(at(20, 6, 2))[0].startswith("scheduled_workflow_skipped_overlap:")
    status["value"] = "snoozed"
    assert sched.tick(at(21, 6, 2))[0].startswith("scheduled_workflow_skipped_overlap:")
    status["value"] = "approved"
    assert sched.tick(at(22, 6, 2))[0].startswith("scheduled_workflow_started:")


def test_failing_run_is_recorded_and_does_not_stop_other_schedules(tmp_path):
    entries = [
        {"id": "bad", "workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC"},
        {"id": "good", "workflow_id": "b", "cron": "0 6 * * *", "timezone": "UTC"},
    ]
    engine = FakeEngine(tmp_path, entries)
    engine.fail = {"a"}
    sched = sync_scheduler(engine)
    sched.tick(datetime(2026, 12, 19, 7, tzinfo=UTC))
    actions = sched.tick(datetime(2026, 12, 20, 6, 2, tzinfo=UTC))
    assert actions == ["scheduled_workflow_started:bad:a", "scheduled_workflow_started:good:b"]
    by_id = {r["schedule_id"]: r for r in rows(engine)}
    assert by_id["bad"]["status"] == "failed"
    assert json.loads(by_id["bad"]["detail"]) == {"error": "RuntimeError: boom"}
    assert by_id["good"]["status"] == "completed"
    assert ("scheduled_workflow.failed", engine.audits[0][1]) == engine.audits[0]
    assert engine.audits[0][1]["trigger"]["schedule_id"] == "bad"
    # Not retried for the same occurrence.
    sched.tick(datetime(2026, 12, 20, 6, 7, tzinfo=UTC))
    assert len(engine.runs) == 2


def test_slow_run_does_not_block_the_tick_or_task_assignment(tmp_path):
    engine = FakeEngine(tmp_path, [{**DAILY, "cron": "* * * * *"}])
    engine.gate = threading.Event()
    engine.runtime = SimpleNamespace(get=lambda: {"state": "running"})
    ticker = Ticker(engine, DaemonTickStore(engine.db), hub=SimpleNamespace(publish=lambda *a, **k: None))
    advanced: list[str] = []
    ticker.actions = [
        ("scheduled_workflows", ticker._action_scheduled_workflows),
        ("advance", lambda: advanced.append("task") or ["advanced_task:t1"]),
    ]
    now = datetime(2026, 12, 20, 6, 0, 30, tzinfo=UTC)
    ticker.wall_clock = lambda: now
    ticker.tick_once()  # baseline
    now += timedelta(seconds=300)
    t0 = time.monotonic()
    row = ticker.tick_once()
    assert time.monotonic() - t0 < 2.0  # the run is blocked on the gate, the tick is not
    assert "advanced_task:t1" in row["actions"] and advanced
    assert len(engine.runs) == 1 and engine.runs[0]["workflow_id"] == "x-ops-self-update"
    engine.gate.set()
    ticker.scheduler.wait_idle()


def test_concurrency_cap_defers_oldest_first_and_starves_nobody(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "MAX_CONCURRENT_RUNS", 1)
    entries = [
        {"id": "hourly", "workflow_id": "a", "cron": "0 * * * *", "timezone": "UTC"},
        {"id": "daily", "workflow_id": "b", "cron": "0 6 * * *", "timezone": "UTC"},
    ]
    engine = FakeEngine(tmp_path, entries)
    engine.gate = threading.Event()
    sched = WorkflowScheduler(engine, 300)
    sched.tick(datetime(2026, 12, 20, 5, 30, tzinfo=UTC))
    actions = sched.tick(datetime(2026, 12, 20, 6, 2, tzinfo=UTC))
    assert actions == ["scheduled_workflow_started:daily:b", "scheduled_workflow_deferred:hourly"]
    engine.gate.set()
    sched.wait_idle()
    assert sched.tick(datetime(2026, 12, 20, 6, 7, tzinfo=UTC)) == ["scheduled_workflow_started:hourly:a"]
    sched.wait_idle()


# ---------------------------------------------------------------------------
# Invalid config
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entry, reason", [
    ("just a string", "entry must be a map"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezon": "UTC"}, "unknown key(s) timezon"),
    ({"cron": "0 6 * * *", "timezone": "UTC"}, "workflow_id is missing"),
    ({"workflow_id": "nope", "cron": "0 6 * * *", "timezone": "UTC"}, "unknown workflow 'nope'"),
    ({"workflow_id": "a", "cron": "0 25 * * *", "timezone": "UTC"}, "hour field '25' is out of range"),
    ({"workflow_id": "a", "cron": "0 6 * * *"}, "timezone is missing"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "Mars/Base"}, "unknown timezone 'Mars/Base'"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "../../etc/passwd"}, "unknown timezone"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC", "inputs": ["x"]}, "inputs must be a map"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC", "inputs": {"a b": 1}}, "not an identifier"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC", "inputs": {"x": object()}}, "inputs.x must be"),
    ({"workflow_id": "x-ops-self-update", "cron": "0 6 * * *", "timezone": "UTC",
      "inputs": {"account_c_project": "z"}}, "has no input(s) account_c_project"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC", "enabled": "no"}, "enabled must be"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC", "catch_up_minutes": -1}, "catch_up_minutes"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC", "id": "has space"}, "id must be"),
    ({"workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC", "project_id": 7}, "project_id must be"),
])
def test_invalid_entries_are_reported_with_a_reason(entry, reason):
    schedules, invalid = parse_schedules([entry], KNOWN)
    assert schedules == []
    assert len(invalid) == 1 and reason in invalid[0][1], invalid


def test_yaml_dates_in_inputs_are_rejected_as_not_plain_data(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path))
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "scheduled_workflows:\n"
        "  - workflow_id: a\n    cron: '0 6 * * *'\n    timezone: UTC\n"
        "    inputs: {since: 2026-01-01}\n"
    )
    _, invalid = parse_schedules(KompanySettings.load(str(cfg)).scheduled_workflows, KNOWN)
    assert "inputs.since must be a string, number, boolean, list or map, not date" in invalid[0][1]


def test_duplicate_ids_and_non_list_value_are_reported():
    entry = {"id": "same", "workflow_id": "a", "cron": "0 6 * * *", "timezone": "UTC"}
    schedules, invalid = parse_schedules([entry, {**entry, "workflow_id": "b"}], KNOWN)
    assert [s.id for s in schedules] == ["same"]
    assert invalid == [("same", "duplicate schedule id 'same'")]
    assert parse_schedules({"workflow_id": "a"}, KNOWN) == ([], [("scheduled_workflows", "must be a list of entries")])


def test_same_workflow_with_different_inputs_gets_separate_schedules():
    base = {"workflow_id": "x-ops-self-update", "cron": "0 6 * * *", "timezone": "UTC"}
    schedules, invalid = parse_schedules([
        {**base, "inputs": {"account_a_project": "one"}},
        {**base, "inputs": {"account_a_project": "two"}},
    ], KNOWN)
    assert invalid == [] and len({s.id for s in schedules}) == 2
    # Identical entries are one schedule, so the copy is reported.
    _, invalid = parse_schedules([base, dict(base)], KNOWN)
    assert len(invalid) == 1 and "duplicate" in invalid[0][1]


def test_bad_entries_never_stop_the_tick_and_good_ones_still_run(tmp_path, caplog):
    entries = [
        {"workflow_id": "a", "cron": "nope", "timezone": "UTC"},
        {"workflow_id": "zzz", "cron": "0 6 * * *", "timezone": "UTC"},
        42,
        {"id": "off", "workflow_id": "c", "cron": "0 6 * * *", "timezone": "UTC", "enabled": False},
        {"id": "ok", "workflow_id": "b", "cron": "0 6 * * *", "timezone": "UTC"},
    ]
    engine = FakeEngine(tmp_path, entries)
    sched = sync_scheduler(engine)
    sched.tick(datetime(2026, 12, 19, 7, tzinfo=UTC))
    actions = sched.tick(datetime(2026, 12, 20, 6, 2, tzinfo=UTC))
    assert actions == [
        "scheduled_workflow_invalid:#0:a:cron needs 5 fields (minute hour day month weekday), got 'nope'",
        "scheduled_workflow_invalid:#1:zzz:unknown workflow 'zzz'",
        "scheduled_workflow_invalid:#2:entry must be a map, not int",
        "scheduled_workflow_started:ok:b",
    ]
    assert [r["workflow_id"] for r in engine.runs] == ["b"]
    # Warned once per process, not every tick.
    sched.tick(datetime(2026, 12, 20, 6, 7, tzinfo=UTC))
    assert sum("unknown workflow 'zzz'" in r.getMessage() for r in caplog.records) == 1


def test_settings_load_keeps_malformed_value_for_the_ticker_to_report(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path))
    cfg = tmp_path / "config.yaml"
    cfg.write_text("scheduled_workflows:\n  - just a string\n  - workflow_id: a\n")
    settings = KompanySettings.load(str(cfg))  # must not raise: engine still boots
    assert settings.scheduled_workflows == ["just a string", {"workflow_id": "a"}]
    cfg.write_text("scheduled_workflows: {workflow_id: a}\n")
    assert KompanySettings.load(str(cfg)).scheduled_workflows == {"workflow_id": "a"}
    cfg.write_text("tick_interval_seconds: 300\n")
    assert KompanySettings.load(str(cfg)).scheduled_workflows == []


# ---------------------------------------------------------------------------
# Same checks as a manual run; inputs are data
# ---------------------------------------------------------------------------


def test_inputs_are_copied_so_a_run_cannot_change_the_next_one(tmp_path):
    engine = FakeEngine(tmp_path, [{**DAILY, "inputs": {"account_a_project": ["p1"]}}])

    def mutate(workflow_id, inputs=None, **kw):
        inputs["account_a_project"].append("evil")
        inputs["injected"] = True
        engine.runs.append(kw)
        return {"status": "completed"}

    engine.run_workflow = mutate
    sched = sync_scheduler(engine)
    sched.tick(at(18, 7))
    sched.tick(at(19, 6, 2))
    schedule = parse_schedules(engine.settings.scheduled_workflows, KNOWN)[0][0]
    assert schedule.inputs == {"account_a_project": ["p1"]}
    assert engine.settings.scheduled_workflows[0]["inputs"] == {"account_a_project": ["p1"]}


def test_input_values_are_not_re_read_as_templates():
    from kompany.core.step_executor import render_prompt

    inputs = {"topic": "{secret} {topic.__class__} ${HOME} $(rm -rf /)"}
    out = render_prompt("Write about {topic}", {**inputs, "secret": "S3CRET"})
    assert out == "Write about {secret} {topic.__class__} ${HOME} $(rm -rf /)"


def test_auto_execute_off_and_suspended_runtime_start_nothing(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY])
    hub = SimpleNamespace(publish=lambda *a, **k: None)
    ticks = DaemonTickStore(engine.db)
    assert "scheduled_workflows" in [n for n, _ in Ticker(engine, ticks, hub=hub).actions]
    assert Ticker(engine, ticks, auto_execute=False, hub=hub)._action_scheduled_workflows() == []
    engine.runtime = SimpleNamespace(get=lambda: {"state": "suspended"})
    ticker = Ticker(engine, ticks, hub=hub)
    assert ticker.tick_once()["outcome"] == "idle_suspended"
    assert ticker.scheduler is None and engine.runs == []


# ---------------------------------------------------------------------------
# End to end with the real engine: run records and approval gates
# ---------------------------------------------------------------------------


def test_real_engine_run_records_trigger_and_keeps_the_approval_gate(monkeypatch, tmp_path):
    from tests.test_workflow_approval_resume import _Agent, _GatedWorkflow, _Registry
    import yaml

    from kompany.core.engine import KompanyEngine

    data = {
        "workflow_id": "gated-wf", "display_name": "Gated",
        "inputs": [{"name": "topic", "required": True}],
        "steps": [
            {"id": "draft", "agent_role": "cmo", "prompt_template": "Draft {topic}", "cost_estimate_usd": 0.1},
            {"id": "ship", "agent_role": "ceo", "prompt_template": "Ship? {draft}",
             "cost_estimate_usd": 0.1, "autonomy_tier": "approval"},
            {"id": "publish", "agent_role": "cmo", "prompt_template": "Publish {ship}",
             "cost_estimate_usd": 0.1, "autonomy_tier": "approval"},
        ],
    }
    path = tmp_path / "gated.yaml"
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setattr("kompany.plugins.loader.discover", lambda: {"workflow": [_GatedWorkflow(path)]})
    monkeypatch.setattr(sw, "known_workflows", _REAL_KNOWN_WORKFLOWS)
    eng = KompanyEngine()
    eng.registry = _Registry()
    _Agent.calls = []
    eng.settings.scheduled_workflows = [{
        "id": "gated-daily", "workflow_id": "gated-wf", "cron": "0 6 * * *",
        "timezone": "Europe/Stockholm", "inputs": {"topic": "launch"},
    }]
    sched = sync_scheduler(eng)
    sched.tick(at(18, 7))
    assert sched.tick(at(19, 6, 2)) == ["scheduled_workflow_started:gated-daily:gated-wf"]
    # The approval-tier step paused the run exactly as a manual run would.
    assert [r for r, _ in _Agent.calls] == ["cmo"]
    row = rows(eng)[0]
    assert row["status"] == "paused" and row["run_id"]
    card = next(r for r in eng.approvals.list_pending() if r.action_type == "workflow_step")
    trigger = card.payload["trigger"]
    assert trigger["type"] == "schedule" and trigger["schedule_id"] == "gated-daily"
    audit = eng.db.execute(
        "SELECT event_type, detail, run_id FROM audit_log WHERE event_type LIKE 'workflow.%' ORDER BY id"
    ).fetchall()
    assert [a["event_type"] for a in audit] == ["workflow.started", "workflow.paused"]
    assert all(json.loads(a["detail"])["trigger"] == trigger for a in audit)
    assert audit[0]["run_id"] == row["run_id"]
    # Card pending: the next day's occurrence is an overlap, not a second card.
    assert sched.tick(at(20, 6, 2))[0].startswith("scheduled_workflow_skipped_overlap:")
    # A revision replaces the card with a successor: still the same run.
    eng.request_approval_revision(card.id, "smaller launch")
    successor = next(r for r in eng.approvals.list_pending() if r.action_type == "workflow_step")
    assert successor.id != card.id and successor.payload["trigger"] == trigger
    assert sched.tick(at(21, 6, 2))[0].startswith("scheduled_workflow_skipped_overlap:")
    # Approving resumes the run; it pauses again at the next gate, new card.
    eng.approve_request(successor.id, actor=Actor("dashboard"))
    gate2 = next(r for r in eng.approvals.list_pending() if r.action_type == "workflow_step")
    assert gate2.payload["step_id"] == "publish" and gate2.payload["trigger"] == trigger
    assert sched.tick(at(22, 6, 2))[0].startswith("scheduled_workflow_skipped_overlap:")
    # Approving the last gate resumes the run. While it executes, the card is
    # already approved; the schedule's claim must still block a new run.
    during: dict = {}
    real_get = eng.registry.get

    def get(role, company_state=None):
        agent = real_get(role, company_state)
        real_call = agent.call

        def call(prompt, *a, **k):
            if prompt.startswith("Publish") and not during:
                during["row"] = rows(eng)[0]["status"]
                during["actions"] = sched.tick(at(23, 6, 2))
            return real_call(prompt, *a, **k)

        agent.call = call
        return agent

    eng.registry.get = get
    eng.approve_request(gate2.id, actor=Actor("dashboard"))
    assert during["row"] == "running"
    assert during["actions"][0].startswith("scheduled_workflow_skipped_overlap:gated-daily:")
    first = rows(eng)[0]
    assert first["status"] == "completed" and first["lease_until"] is None
    assert json.loads(first["detail"])["resumed_run_id"]
    # The run finished: the next occurrence starts normally.
    assert sched.tick(at(24, 6, 2)) == ["scheduled_workflow_started:gated-daily:gated-wf"]
    resumed = eng.db.execute(
        "SELECT detail FROM audit_log WHERE event_type = 'workflow.completed' ORDER BY id"
    ).fetchone()
    assert json.loads(resumed["detail"])["trigger"] == trigger
    # A manual run carries no trigger.
    manual = eng.run_workflow("gated-wf", {"topic": "x"})
    assert "trigger" not in manual


# ---------------------------------------------------------------------------
# Status view and real registry
# ---------------------------------------------------------------------------


def test_describe_schedules_shows_validity_next_occurrence_and_runs(tmp_path):
    engine = FakeEngine(tmp_path, [DAILY, {"workflow_id": "a", "cron": "bad", "timezone": "UTC"}])
    sched = sync_scheduler(engine)
    sched.tick(at(18, 7))
    sched.tick(at(19, 6, 2))
    out = describe_schedules(engine, at(19, 12))
    bad, good = out
    assert bad["valid"] is False and "cron needs 5 fields" in bad["error"]
    assert good["id"] == "x-ops-daily" and good["next_occurrence"] == "2026-12-20T06:00:00+01:00"
    assert good["inputs"] == ["account_a_project"]
    assert good["recent_runs"][0]["status"] == "completed"


def test_real_registry_lists_builtin_workflows_with_declared_inputs():
    known = _REAL_KNOWN_WORKFLOWS()
    assert known is not None and "idea-validation" in known
    assert "idea" in known["idea-validation"]
    assert parse_schedule(
        {"workflow_id": "idea-validation", "cron": "0 6 * * *", "timezone": "UTC",
         "inputs": {"idea": "x"}}, known
    ).workflow_id == "idea-validation"


def test_cli_schedules_command_lists_entries_and_never_runs(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from kompany.interfaces.cli import app

    engine = FakeEngine(tmp_path, [XOPS, {"workflow_id": "a", "cron": "bad", "timezone": "UTC"}])
    monkeypatch.setattr("kompany.interfaces.cli_parts.workflows._get_engine", lambda config=None: engine)
    res = CliRunner().invoke(app, ["workflows", "schedules", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output[res.output.index("["):])
    assert [r["valid"] for r in payload] == [False, True]
    res = CliRunner().invoke(app, ["workflows", "schedules"], env={"COLUMNS": "200"})
    assert res.exit_code == 0 and "x-ops-daily" in res.output and "invalid" in res.output
    assert "today=date (" in res.output
    assert engine.runs == [] and rows(engine) == []


def test_tick_leaves_no_open_transaction_that_would_block_other_processes(tmp_path):
    """Regression: an UPDATE that touches no row still opens a write
    transaction; left open, it held the SQLite write lock and a second
    process timed out with 'database is locked'."""
    engine = FakeEngine(tmp_path, [DAILY])
    sched = sync_scheduler(engine)
    for now in (at(18, 7), at(19, 6, 2), at(19, 6, 7)):
        sched.tick(now)
        assert engine.db.conn.in_transaction is False
    WorkflowScheduler(FakeEngine(tmp_path, []), 300).tick(at(19, 6, 12))
    assert engine.db.conn.in_transaction is False


def test_resumed_run_claim_records_failure_and_ignores_manual_runs(tmp_path):
    from kompany.core.scheduled_workflows import resumed_run_claim

    engine = FakeEngine(tmp_path, [DAILY])
    engine.result = {"status": "paused", "approval_id": "a1"}
    sched = sync_scheduler(engine)
    sched.tick(at(18, 7))
    sched.tick(at(19, 6, 2))
    trigger = engine.runs[0]["trigger"]
    with resumed_run_claim(engine, None) as holder:  # manual: no-op
        assert holder == {}
    assert rows(engine)[0]["status"] == "paused"
    with pytest.raises(RuntimeError):
        with resumed_run_claim(engine, trigger):
            row = rows(engine)[0]
            assert row["status"] == "running" and row["owner"].startswith("resume:")
            from kompany.core.drain import get_drain_registry

            assert get_drain_registry().counts()["workflow_run"] >= 1
            raise RuntimeError("step crashed")
    row = rows(engine)[0]
    assert row["status"] == "failed" and row["lease_until"] is None
    assert engine.db.conn.in_transaction is False


def test_lease_is_renewed_without_ticks_and_run_counts_for_drain(tmp_path, monkeypatch):
    """A live run keeps its lease even when its ticker does not tick again
    (a long advance step), and a deployment drain waits for it."""
    from kompany.core.drain import get_drain_registry

    monkeypatch.setattr(sw, "MIN_LEASE_SECONDS", 3)  # lease 3 s, renewed every 1 s
    entries = [{**DAILY, "cron": "* * * * *", "timezone": "UTC"}]
    engine = FakeEngine(tmp_path, entries)
    engine.gate = threading.Event()
    sched = WorkflowScheduler(engine, 1)
    base = get_drain_registry().counts()["workflow_run"]
    t0 = datetime.now(UTC)
    sched.tick(t0 - timedelta(minutes=2))
    assert sched.tick(t0)[0].startswith("scheduled_workflow_started:")
    first_lease = rows(engine)[0]["lease_until"]
    # Counted from the claim on, even before the worker thread is scheduled.
    assert get_drain_registry().counts()["workflow_run"] == base + 1
    time.sleep(4.5)  # past the original lease, no tick in between
    other = WorkflowScheduler(FakeEngine(tmp_path, entries), 1)
    other._renew_and_reap(datetime.now(UTC))  # another process reaping
    row = rows(engine)[0]
    assert row["status"] == "running" and row["lease_until"] > first_lease
    engine.gate.set()
    sched.wait_idle()
    assert rows(engine)[0]["status"] == "completed"
    assert get_drain_registry().counts()["workflow_run"] == base


def test_drain_count_returns_to_zero_for_inline_and_dead_spawns(tmp_path):
    from kompany.core.drain import get_drain_registry

    base = get_drain_registry().counts()["workflow_run"]
    engine = FakeEngine(tmp_path, [DAILY])
    sync_scheduler(engine).tick(at(18, 7))
    sync_scheduler(engine).tick(at(19, 6, 2))  # inline run
    WorkflowScheduler(engine, 300, spawn=lambda *a: None).tick(at(20, 6, 2))  # never runs
    assert get_drain_registry().counts()["workflow_run"] == base


def test_claim_is_atomic_with_the_pending_approval_check(tmp_path):
    """Two processes: this one's pre-check saw no card, then the other
    process's run paused and filed one before the claim. The claim itself
    must still refuse (Codex review)."""
    import uuid as _uuid

    engine = FakeEngine(tmp_path, [DAILY])
    sched = sync_scheduler(engine)
    sched.tick(at(18, 7))
    sched._paused_pending = lambda schedule: False  # the stale pre-check
    # The other process's paused run: card filed, row already 'paused'.
    engine.db.execute(
        "INSERT INTO approval_requests (id, status, action_type, summary, payload) VALUES (?, ?, ?, ?, ?)",
        (_uuid.uuid4().hex, "pending", "workflow_step", "gate",
         json.dumps({"trigger": {"type": "schedule", "schedule_id": "x-ops-daily"}})),
    )
    engine.db.execute(
        "INSERT INTO approval_requests (id, status, action_type, summary, payload) VALUES (?, ?, ?, ?, ?)",
        (_uuid.uuid4().hex, "pending", "other", "unrelated", "not json"),
    )
    engine.db.commit()
    actions = sched.tick(at(19, 6, 2))
    assert actions == ["scheduled_workflow_skipped_overlap:x-ops-daily:2026-12-19T05:00:00+00:00"]
    assert engine.runs == []
    engine.db.execute("UPDATE approval_requests SET status = 'approved' WHERE action_type = 'workflow_step'")
    engine.db.commit()
    assert sched.tick(at(20, 6, 2)) == ["scheduled_workflow_started:x-ops-daily:x-ops-self-update"]


def test_company_merge_keeps_occurrence_claims_so_nothing_reruns(tmp_path):
    from kompany.state.merge_company import merge_company

    local_dir, other_dir = tmp_path / "local", tmp_path / "other"
    local = FakeEngine(local_dir, [DAILY])
    other = FakeEngine(other_dir, [DAILY])
    for e in (local, other):
        e.db.execute("INSERT OR REPLACE INTO company_config(key, value) VALUES ('company_name', 'Acme')")
        e.db.commit()
    sync_scheduler(local).tick(at(18, 7))  # local baselined, never ran 06:00 on the 19th
    sync_scheduler(other).tick(at(18, 7))
    sync_scheduler(other).tick(at(19, 6, 2))  # the other copy ran it
    other.db.close()
    report = merge_company(local.db, other_dir / "kompany.db")
    assert report.inserted["scheduled_workflow_runs"] == 1
    sync_scheduler(local).tick(at(19, 6, 7))  # still within catch-up: must not run again
    assert local.runs == [] and len(other.runs) == 1


# ---------------------------------------------------------------------------
# occurrence_inputs: values taken from the occurrence (x-ops-self-update's today)
# ---------------------------------------------------------------------------

XOPS = {
    "id": "x-ops-daily",
    "workflow_id": "x-ops-self-update",
    "cron": "0 6 * * *",
    "timezone": "Europe/Stockholm",
    "inputs": {"account_a_project": "project-a", "account_b_project": "project-b"},
    "occurrence_inputs": {"today": "date"},
}


def _run_once(tmp_path, entry, first, then):
    engine = FakeEngine(tmp_path, [entry])
    sched = sync_scheduler(engine)
    sched.tick(first)
    actions = sched.tick(then)
    return engine, actions


def test_occurrence_date_normal_run(tmp_path):
    engine, actions = _run_once(tmp_path, XOPS, at(18, 7), at(19, 6, 3))
    assert actions == ["scheduled_workflow_started:x-ops-daily:x-ops-self-update"]
    assert engine.runs[0]["inputs"] == {
        "account_a_project": "project-a", "account_b_project": "project-b", "today": "2026-12-19",
    }
    assert engine.runs[0]["trigger"]["occurrence_inputs"] == {"today": "2026-12-19"}


def test_occurrence_date_is_the_due_date_when_the_start_is_after_midnight(tmp_path):
    late = {**XOPS, "cron": "58 23 * * *"}
    engine, _ = _run_once(tmp_path, late, at(18, 12), at(20, 0, 2))  # due 19th 23:58, tick 00:02
    assert engine.runs[0]["inputs"]["today"] == "2026-12-19"


def test_occurrence_date_after_downtime_catch_up_is_the_missed_date(tmp_path):
    late = {**XOPS, "cron": "30 23 * * *"}
    engine, _ = _run_once(tmp_path, late, at(18, 12), at(20, 5, 0))  # back up at 05:00 next day
    assert engine.runs[0]["trigger"]["occurrence"] == "2026-12-19T22:30:00+00:00"
    assert engine.runs[0]["inputs"]["today"] == "2026-12-19"


@pytest.mark.parametrize("tz, cron, first, then, utc_day, local_day", [
    # Auckland is UTC+13 in December: 06:00 local on the 20th is 17:00 UTC on the 19th.
    ("Pacific/Auckland", "0 6 * * *", datetime(2026, 12, 18, 0, 0, tzinfo=UTC),
     datetime(2026, 12, 19, 17, 3, tzinfo=UTC), "2026-12-19", "2026-12-20"),
    # Los Angeles is UTC-8: 20:00 local on the 19th is 04:00 UTC on the 20th.
    ("America/Los_Angeles", "0 20 * * *", datetime(2026, 12, 18, 0, 0, tzinfo=UTC),
     datetime(2026, 12, 20, 4, 3, tzinfo=UTC), "2026-12-20", "2026-12-19"),
])
def test_occurrence_date_uses_the_schedule_timezone_not_utc(tmp_path, tz, cron, first, then, utc_day, local_day):
    engine, _ = _run_once(tmp_path, {**XOPS, "timezone": tz, "cron": cron}, first, then)
    assert engine.runs[0]["trigger"]["occurrence"][:10] == utc_day
    assert engine.runs[0]["inputs"]["today"] == local_day


@pytest.mark.parametrize("change, reason", [
    ({"occurrence_inputs": {"today": "datetime"}}, "unknown kind 'datetime' (known: date)"),
    ({"occurrence_inputs": {"today": "{date}"}}, "unknown kind"),
    ({"occurrence_inputs": ["today"]}, "occurrence_inputs must be a map"),
    ({"occurrence_inputs": {"to day": "date"}}, "not an identifier"),
    ({"inputs": {"today": "2026-01-01"}}, "today set in both inputs and occurrence_inputs"),
    ({"occurrence_inputs": {"yesterday": "date"}}, "has no input(s) yesterday"),
])
def test_occurrence_inputs_invalid_config_is_reported(change, reason):
    entry = {**XOPS, **change}
    if "inputs" in change:
        entry["inputs"] = {**XOPS["inputs"], **change["inputs"]}
    schedules, invalid = parse_schedules([entry], KNOWN)
    assert schedules == [] and len(invalid) == 1 and reason in invalid[0][1], invalid


def test_occurrence_inputs_count_in_derived_identity_and_show_in_schedules(tmp_path):
    base = {k: v for k, v in XOPS.items() if k not in ("id", "occurrence_inputs")}
    with_date = parse_schedule({**base, "occurrence_inputs": {"today": "date"}}, KNOWN)
    without = parse_schedule(base, KNOWN)
    assert with_date.id != without.id
    engine = FakeEngine(tmp_path, [XOPS])
    row = describe_schedules(engine, at(19, 12))[0]
    assert row["occurrence_inputs"] == {"today": "date"}
    assert row["next_occurrence_inputs"] == {"today": "2026-12-20"}


class _TodayWorkflowPlugin:
    """A workflow that needs today exactly the way x-ops-self-update does:
    a paid LLM step that uses {today}, then a python step that refuses a
    missing or malformed date, then an approval gate and a final step."""

    workflow_id = "today-wf"
    display_name = "Today"

    def __init__(self, path):
        self.yaml_path = path
        self.seen: list[str] = []
        self.python_callables = {"reconcile": self._reconcile}

    def _reconcile(self, prior_outputs, ctx):
        from datetime import date

        value = (getattr(ctx, "initial_inputs", None) or {}).get("today")
        text = "" if value is None else str(value).strip()
        if not text:
            raise ValueError("today is required and must be an ISO YYYY-MM-DD date")
        date.fromisoformat(text)
        self.seen.append(text)
        return {"today": text}

    def estimate_cost(self):
        from kompany.plugins.contract import CostEstimate

        return CostEstimate(llm_usd=0.5)


def _today_engine(monkeypatch, tmp_path, entry):
    import yaml

    from kompany.core.engine import KompanyEngine
    from tests.test_workflow_approval_resume import _Agent, _Registry

    data = {
        "workflow_id": "today-wf", "display_name": "Today",
        "steps": [
            {"id": "distill", "agent_role": "cmo", "prompt_template": "Date: {today} for {account_a_project}",
             "cost_estimate_usd": 0.4},
            {"id": "reconcile", "agent_role": "cmo", "python_callable": "reconcile", "cost_estimate_usd": 0.0},
            {"id": "gate", "agent_role": "ceo", "prompt_template": "Approve {reconcile}",
             "cost_estimate_usd": 0.1, "autonomy_tier": "approval"},
            {"id": "after", "agent_role": "cmo", "python_callable": "reconcile", "cost_estimate_usd": 0.0},
        ],
    }
    path = tmp_path / "today.yaml"
    path.write_text(yaml.safe_dump(data))
    plugin = _TodayWorkflowPlugin(path)
    monkeypatch.setattr("kompany.plugins.loader.discover", lambda: {"workflow": [plugin]})
    monkeypatch.setattr(sw, "known_workflows", _REAL_KNOWN_WORKFLOWS)
    eng = KompanyEngine()
    eng.registry = _Registry()
    _Agent.calls = []
    eng.settings.scheduled_workflows = [entry]
    return eng, plugin, _Agent


def test_workflow_requiring_today_runs_from_a_schedule_and_resume_keeps_the_date(monkeypatch, tmp_path):
    entry = {"id": "today-daily", "workflow_id": "today-wf", "cron": "58 23 * * *",
             "timezone": "Europe/Stockholm", "inputs": {"account_a_project": "project-a"},
             "occurrence_inputs": {"today": "date"}}
    eng, plugin, agent = _today_engine(monkeypatch, tmp_path, entry)
    sched = sync_scheduler(eng)
    sched.tick(at(18, 12))
    assert sched.tick(at(20, 0, 2)) == ["scheduled_workflow_started:today-daily:today-wf"]
    assert plugin.seen == ["2026-12-19"]  # due date, not the start date (20th)
    row = rows(eng)[0]
    assert row["status"] == "paused"
    card = next(r for r in eng.approvals.list_pending() if r.action_type == "workflow_step")
    assert card.payload["inputs"]["today"] == "2026-12-19"
    # Approved days later: the resumed run keeps the occurrence's date.
    eng.approve_request(card.id, actor=Actor("dashboard"))
    assert plugin.seen == ["2026-12-19", "2026-12-19"]
    assert rows(eng)[0]["status"] == "completed"


def test_workflow_requiring_today_fails_cleanly_without_occurrence_inputs(monkeypatch, tmp_path):
    entry = {"id": "today-daily", "workflow_id": "today-wf", "cron": "0 6 * * *",
             "timezone": "Europe/Stockholm", "inputs": {"account_a_project": "project-a"}}
    eng, plugin, agent = _today_engine(monkeypatch, tmp_path, entry)
    sched = sync_scheduler(eng)
    sched.tick(at(18, 12))
    sched.tick(at(19, 6, 2))
    assert plugin.seen == []
    row = rows(eng)[0]
    assert row["status"] == "failed"
    assert "today is required" in json.loads(row["detail"])["error"]

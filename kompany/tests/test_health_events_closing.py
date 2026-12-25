"""Watchdog events close after recovery, doctor counts all of them, bulk resolve (#193)."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from kompany.core.doctor import check_health_events
from kompany.core.engine import KompanyEngine
from kompany.llm.client import LLMResponse
from kompany.llm.providers import Provider


@pytest.fixture()
def engine():
    return KompanyEngine()


def _event(engine, kind="retry_exhausted", model="m-1", task_id=None, age_days=0):
    eid = engine.health_events.record(kind, task_id=task_id, detail={"model": model})["id"]
    engine.db.execute(
        "UPDATE health_events SET created_at = datetime('now', ?) WHERE id = ?", (f"-{age_days} days", eid)
    )
    engine.db.commit()
    return eid


def _status(engine, eid):
    return engine.health_events.get(eid)["status"]


def _call_succeeds(engine, model):
    resp = LLMResponse(text="ok", input_tokens=1, output_tokens=1, cost_usd=0.0, model=model)
    engine.llm._record_success(resp, Provider.ANTHROPIC, model, "hi", "CEO", None)


def test_successful_call_closes_the_events_it_proves_wrong(engine):
    same = [_event(engine, "retry_exhausted"), _event(engine, "silent_run")]
    other_model = _event(engine, model="m-2", age_days=6)
    retired_model = _event(engine, model="m-2", age_days=8)
    of_a_task = _event(engine, task_id="t1", age_days=30)
    other_kind = _event(engine, "runway_alert", age_days=30)

    _call_succeeds(engine, "m-1")

    assert [_status(engine, e) for e in [*same, retired_model]] == ["resolved"] * 3
    assert [_status(engine, e) for e in (other_model, of_a_task, other_kind)] == ["open"] * 3
    rows = engine.db.execute("SELECT detail FROM audit_log WHERE event_type = 'health.resolved'").fetchall()
    assert [json.loads(r["detail"])["count"] for r in rows] == [3]

    _call_succeeds(engine, "m-1")  # nothing left to close: no second audit entry
    assert engine.db.execute("SELECT COUNT(*) FROM audit_log WHERE event_type = 'health.resolved'").fetchone()[0] == 1


def test_doctor_counts_every_open_event(engine):
    for _ in range(200):
        _event(engine, "silent_run")
    n = check_health_events(engine)
    assert n["detail"] == "200 open"
    assert n["children"][0]["detail"].startswith("200 open, newest 20")
    engine.health_events.close_recovered("m-1")
    assert check_health_events(engine)["status"] == "ok"


def test_bulk_resolve_touches_only_matching_rows(engine):
    from kompany.interfaces.cli import app

    old = _event(engine, age_days=30)
    kept = [_event(engine), _event(engine, "silent_run", age_days=30)]
    before = engine.db.execute("SELECT date('now', '-7 days')").fetchone()[0]
    args = ["health", "resolve", "--kind", "retry_exhausted", "--before", before, "--json"]

    r = CliRunner().invoke(app, [*args, "--dry-run"])
    assert r.exit_code == 0 and json.loads(r.output)["count"] == 1
    assert _status(engine, old) == "open"

    r = CliRunner().invoke(app, args)
    assert r.exit_code == 0 and json.loads(r.output)["count"] == 1
    assert _status(engine, old) == "resolved" and [_status(engine, e) for e in kept] == ["open", "open"]


@pytest.mark.parametrize("args", [
    [],
    ["--kind", "silent_run"],
    ["--before", "2026-01-01"],
    ["he_1", "--dry-run"],
    ["he_1", "--kind", "silent_run", "--before", "2026-01-01"],
    ["--kind", "silent_run", "--before", "yesterday"],
    ["--kind", "silent_run", "--before", "now"],
    ["--kind", "nope", "--before", "2026-01-01"],
    ["--kind", "silent_run", "--before", "2026-01-01", "--action", "dismiss"],
])
def test_bulk_resolve_refuses_unclear_requests(engine, args):
    from kompany.interfaces.cli import app

    eid = _event(engine, "silent_run", age_days=3000)
    assert CliRunner().invoke(app, ["health", "resolve", *args]).exit_code == 1
    assert _status(engine, eid) == "open"

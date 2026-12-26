"""A workflow whose data step finds nothing ends as ``no_data`` (contract 1.5.0).

Three cases on the real engine: records present, no records, and a read that
fails. Only the first may reach a model.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
import yaml
from typer.testing import CliRunner

from kompany.core import scheduled_workflows as sw
from kompany.core.engine import KompanyEngine
from kompany.plugins import NoData
from kompany.plugins.contract import CostEstimate, Workflow


class _Resp:
    text = "lesson"
    cost_usd = 0.01


class _Registry:
    def __init__(self):
        self.prompts: list[str] = []

    def get(self, role, company_state=None):
        return self

    def call(self, prompt, **_):
        self.prompts.append(prompt)
        return _Resp()


def _read(prior, ctx):
    episode = ctx.read_episode(ctx.initial_inputs["project"])
    if episode is None:
        raise NoData("no records for the project")
    return episode["summary"]


class _Learn(Workflow):
    workflow_id = "learn-wf"
    display_name = "Learn"
    python_callables = {"read": _read}

    def __init__(self, path):
        self.yaml_path = path
        path.write_text(yaml.safe_dump({
            "workflow_id": self.workflow_id, "display_name": self.display_name,
            "steps": [
                {"id": "records", "agent_role": "coo", "python_callable": "read"},
                {"id": "distill", "agent_role": "cmo", "prompt_template": "Learn from: {records}"},
            ],
        }))

    def estimate_cost(self):
        return CostEstimate(llm_usd=0.0)


@pytest.fixture()
def engine(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "kompany.plugins.loader.discover", lambda: {"workflow": [_Learn(tmp_path / "wf.yaml")]}
    )
    eng = KompanyEngine()
    eng.registry = _Registry()
    return eng


def _episode(eng, project_id="p1"):
    eng.db.execute(
        "INSERT INTO project_episodes (project_id, summary, payload_json, retention_tier)"
        " VALUES (?, 'three posts, one reply', NULL, 'summary')", (project_id,),
    )
    eng.db.commit()


def _audit(eng):
    return [(r["event_type"], json.loads(r["detail"])) for r in eng.db.execute(
        "SELECT event_type, detail FROM audit_log WHERE event_type LIKE 'workflow.%' ORDER BY id"
    )]


def test_records_reach_the_prompt_and_the_run_completes(engine):
    _episode(engine)
    result = engine.run_workflow("learn-wf", {"project": "p1"})
    assert result["status"] == "completed" and result["ok"] is True
    assert "reason" not in result
    assert engine.registry.prompts == ["Learn from: three posts, one reply"]


def test_no_records_ends_the_run_without_a_model_call(engine):
    result = engine.run_workflow("learn-wf", {"project": "p1"})
    assert engine.registry.prompts == []
    assert result["status"] == "no_data" and result["ok"] is False
    assert result["no_data_at"] == "records"
    assert result["reason"] == "no records for the project"
    assert result["total_cost_usd"] == 0
    assert [s["step_id"] for s in result["steps"]] == ["records"]
    assert result["steps"][0]["error"] is None
    events = _audit(engine)
    assert [e for e, _ in events] == ["workflow.started", "workflow.no_data"]
    assert events[-1][1]["reason"] == "no records for the project"


def test_read_failure_is_failed_not_no_data(engine, monkeypatch):
    def broken(project_id):
        raise OSError("disk read error")

    monkeypatch.setattr(engine.episodes, "get", broken)
    result = engine.run_workflow("learn-wf", {"project": "p1"})
    assert engine.registry.prompts == []
    assert result["status"] == "failed" and result["ok"] is False
    assert "disk read error" in result["steps"][0]["error"]
    assert [e for e, _ in _audit(engine)] == ["workflow.started", "workflow.failed"]


def test_schedule_row_says_no_data_with_the_reason(engine):
    engine.settings.scheduled_workflows = [{
        "id": "learn-daily", "workflow_id": "learn-wf", "cron": "0 6 * * *",
        "timezone": "UTC", "inputs": {"project": "p1"},
    }]
    schedules, invalid = sw.parse_schedules(engine.settings.scheduled_workflows, {"learn-wf": None})
    assert not invalid
    scheduler = sw.WorkflowScheduler(engine)
    due = datetime(2026, 12, 26, 6, tzinfo=UTC)
    engine.db.execute(
        "INSERT INTO scheduled_workflow_runs (schedule_id, occurrence_utc, workflow_id, status, owner, claimed_at)"
        " VALUES (?, ?, 'learn-wf', 'running', ?, '2026-12-26T06:00:00+00:00')",
        ("learn-daily", sw._iso(due), scheduler.owner),
    )
    engine.db.commit()
    scheduler.run_claimed(schedules[0], due, {"type": "schedule"})
    row = engine.db.execute("SELECT status, detail FROM scheduled_workflow_runs").fetchone()
    assert row["status"] == "no_data"
    assert json.loads(row["detail"])["reason"] == "no records for the project"


def test_cli_prints_no_data(engine, monkeypatch):
    from kompany.interfaces.cli import app
    from kompany.interfaces.cli_parts import workflows as cli

    monkeypatch.setattr(cli, "_get_engine", lambda config=None: engine)
    out = CliRunner().invoke(app, ["workflows", "run", "learn-wf", "--json-inputs", '{"project": "p1"}'])
    assert out.exit_code == 0, out.output
    assert "no data" in out.output and "Learn" not in engine.registry.prompts
    assert "ok" not in out.output.split("Workflow learn-wf:")[1]

"""Ledger-only project creation (#142): gated, no tasks, no agent work."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from kompany.core.bare_project import ACTION_PROJECT_CREATE, is_ledger_only
from kompany.core.engine import KompanyEngine
from kompany.core.runner import ProjectRunner
from kompany.state.models import Project, ProjectStatus, ProjectType
from kompany.core.approval_identity import Actor


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Co", 50.0)
    return e


def _audit(e, event):
    return e.db.execute(
        "SELECT detail FROM audit_log WHERE event_type = ?", (event,)
    ).fetchall()


def _no_decompose(monkeypatch):
    def boom(self, project):
        raise AssertionError("ledger-only project must not be decomposed")

    monkeypatch.setattr(ProjectRunner, "_decompose", boom)


def test_request_files_approval_and_creates_nothing(engine):
    before = len(engine.projects.list_all())
    res = engine.request_project_create("Web e-commerce", "revenue", 0)
    assert res["status"] == "pending_approval"
    assert len(engine.projects.list_all()) == before
    card = engine.approvals.get(res["approval_id"])
    assert card.action_type == ACTION_PROJECT_CREATE
    assert card.payload == {"name": "Web e-commerce", "type": "revenue", "budget": 0.0}
    assert len(_audit(engine, "project.create_requested")) == 1


def test_approve_creates_ledger_only_project_that_books_revenue(engine, monkeypatch):
    _no_decompose(monkeypatch)
    res = engine.request_project_create("Shop", "revenue")
    out = engine.approve_request(res["approval_id"], actor=Actor("dashboard"))
    pid = out["effect"]["project_id"]
    project = engine.projects.get(pid)
    assert project.status == ProjectStatus.ACTIVE and is_ledger_only(project)
    assert pid in {p.id for p in engine.projects.list_active()}
    booked = engine.book_revenue(pid, 40.0, "order", "o-1", source="woocommerce")
    assert booked["created"] is True and booked["budget"]["revenue"] == pytest.approx(40.0)
    assert engine.projects.list_tasks(pid) == []
    assert len(_audit(engine, "project.created")) == 1
    # Replayed approval does not create a second project.
    engine.approve_request(res["approval_id"], actor=Actor("dashboard"))
    assert [p.name for p in engine.projects.list_all()].count("Shop") == 1


def test_ledger_only_project_never_runs(engine, monkeypatch):
    _no_decompose(monkeypatch)
    res = engine.request_project_create("Bucket")
    pid = engine.approve_request(res["approval_id"], actor=Actor("dashboard"))["effect"]["project_id"]
    runner = ProjectRunner(engine)
    assert runner.run_one_pending(pid) is None
    runner._ensure_tasks(engine.projects.get(pid))
    assert engine.projects.list_tasks(pid) == []
    dispatcher = getattr(engine, "lane_dispatcher", None)
    if dispatcher is not None:
        assert dispatcher._project_runnable(pid, set()) is False
        assert dispatcher._oldest_eligible_project(set()) != pid
    assert engine.cost_tracker.run_total() == pytest.approx(0.0)


def test_duplicate_names_are_refused(engine):
    engine.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    with pytest.raises(ValueError, match="duplicate name"):
        engine.request_project_create("  shop ")
    first = engine.request_project_create("New shop")
    with pytest.raises(ValueError, match="already asks"):
        engine.request_project_create("NEW SHOP")
    # A cancelled project frees its name.
    engine.projects.update_status("p1", ProjectStatus.CANCELLED)
    assert engine.request_project_create("Shop")["status"] == "pending_approval"
    assert first["status"] == "pending_approval"


def test_name_taken_while_waiting_is_not_created_twice(engine):
    res = engine.request_project_create("Race")
    engine.projects.create(Project(id="p9", name="race", type=ProjectType.REVENUE))
    out = engine.approve_request(res["approval_id"], actor=Actor("dashboard"))
    assert out["effect"] == {"status": "duplicate", "project_id": "p9"}
    assert [p.name.casefold() for p in engine.projects.list_all()].count("race") == 1


def test_reject_is_audited_and_creates_nothing(engine):
    before = len(engine.projects.list_all())
    res = engine.request_project_create("Nope")
    out = engine.reject_request(res["approval_id"], reason="not now", actor=Actor("dashboard"))
    assert out["effect"] == {"status": "declined"}
    assert len(engine.projects.list_all()) == before
    assert len(_audit(engine, "project.create_rejected")) == 1


@pytest.mark.parametrize(
    "args,match",
    [(("", "revenue", 0), "empty"), (("X", "bogus", 0), "type"), (("X", "revenue", -1), ">= 0")],
)
def test_invalid_input(engine, args, match):
    with pytest.raises(ValueError, match=match):
        engine.request_project_create(*args)


def test_budget_is_funded_on_approval(engine):
    res = engine.request_project_create("Funded", budget=20.0)
    pid = engine.approve_request(res["approval_id"], actor=Actor("dashboard"))["effect"]["project_id"]
    assert engine.project_budget(pid)["funded"] == pytest.approx(20.0)


def test_cli_project_create_then_approve(engine, monkeypatch, tmp_path):
    from kompany.interfaces import cli
    import kompany.interfaces.cli_parts.common as common

    monkeypatch.setattr(common, "_get_engine", lambda config=None: engine)
    for mod in ("projects", "approvals"):
        monkeypatch.setattr(
            f"kompany.interfaces.cli_parts.{mod}._get_engine", lambda config=None: engine
        )
    runner = CliRunner()
    r = runner.invoke(cli.app, ["project-create", "--name", "Web shop", "--type", "revenue"])
    assert r.exit_code == 0, r.output
    assert "kompany approve" in r.output
    approval_id = engine.approvals.list_pending()[-1].id
    dup = runner.invoke(cli.app, ["project-create", "--name", "web shop"])
    assert dup.exit_code == 1 and "duplicate name" in dup.output
    # The command line approves only when it names who acts for the founder.
    words = tmp_path / "owner-words.txt"
    words.write_text("Yes, go ahead. (made-up text)", encoding="utf-8")
    assert runner.invoke(cli.app, ["approve", approval_id, "--as", "coo", "--owner-words-file", str(words)]).exit_code == 0
    listed = runner.invoke(cli.app, ["projects", "--json"])
    assert "Web shop" in listed.output

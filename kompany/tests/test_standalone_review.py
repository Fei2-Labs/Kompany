"""Acceptance tests for standalone C-suite review (issue #94).

Runs offline with stubbed provider calls: the real agent registry, real
``LLMClient`` / ``CostTracker`` / ledger path, and real SQLite stores, so
the tests cover CLI, REST, SDK, persistence, cost attribution, and the
hash/re-review contract without any paid API call.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.core import standalone_review
from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.interfaces.cli import app as cli_app
from kompany.llm.client import LLMResponse
from kompany.state.models import Project, ProjectType

runner = CliRunner()

TEXT = "One launch post about the example product. (made-up copy)"
EDITED = TEXT + " Edited after review."


def _stub_provider(engine: KompanyEngine, text: str = "No defects.\nPASS"):
    """Replace the provider call with a scripted offline LLMResponse."""
    calls: list[str] = []

    def fake_invoke(provider, model, system, prompt, max_tokens, **kwargs):
        calls.append(prompt)
        return LLMResponse(
            text=text,
            input_tokens=100,
            output_tokens=20,
            cost_usd=0.0,
            model=model,
        )

    engine.llm._invoke_provider = fake_invoke
    return calls


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    _stub_provider(e)
    return e


@pytest.fixture
def project(engine):
    return engine.projects.create(
        Project(name="Example launch", type=ProjectType.REVENUE, plan={})
    )


def _ai_rows(engine) -> list[dict]:
    rows = engine.db.execute(
        "SELECT * FROM ledger WHERE category = 'ai_cost' ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def _side_effect_counts(engine) -> dict[str, int]:
    tables = (
        "tasks",
        "approval_requests",
        "decisions",
        "channel_outbox",
    )
    counts: dict[str, int] = {}
    for table in tables:
        try:
            row = engine.db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            counts[table] = int(row["n"])
        except Exception:  # noqa: BLE001 — table absent in older schema
            counts[table] = 0
    return counts


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_review_persists_record_and_books_cost(engine, project, tmp_path, monkeypatch):
    text_file = tmp_path / "post.txt"
    text_file.write_text(TEXT, encoding="utf-8")
    before = _side_effect_counts(engine)
    monkeypatch.setattr("kompany.interfaces.cli._get_engine", lambda config=None: engine)

    result = runner.invoke(cli_app, [
        "review", str(text_file),
        "--class", "published_content",
        "--surface", "x",
        "--project", project.id,
        "--json",
    ])

    assert result.exit_code == 0, result.output
    record = json.loads(result.output)
    assert record["verdict"] == "PASS"
    assert record["deliverable_class"] == "published_content"
    assert record["surface"] == "x"
    assert record["project_id"] == project.id
    assert record["roles"] == ["cmo", "cv"]
    assert record["content_hash"] == hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
    assert record["cost_usd"] > 0
    assert {f["role"] for f in record["findings"]} == {"cmo", "cv"}
    assert all(f["verdict"] == "PASS" for f in record["findings"])

    # Queryable from SQLite, not just the CLI response.
    stored = standalone_review.get_review(engine, record["id"])
    assert stored is not None and stored["verdict"] == "PASS"
    assert standalone_review.list_reviews(engine, project_id=project.id) == [stored]

    # Ledger shows the review's real LLM cost attributed to the project.
    ai_rows = _ai_rows(engine)
    assert len(ai_rows) == 2
    assert all(r["project_id"] == project.id for r in ai_rows)
    booked = -sum(float(r["amount"]) for r in ai_rows)
    assert booked == pytest.approx(record["cost_usd"])

    # No tasks, plans, approvals, or outward actions created.
    assert _side_effect_counts(engine) == before
    assert engine.projects.list_tasks(project.id) == []
    assert engine.approvals.list_pending() == []


def test_cli_review_reads_stdin(engine, monkeypatch):
    monkeypatch.setattr("kompany.interfaces.cli._get_engine", lambda config=None: engine)
    result = runner.invoke(
        cli_app,
        ["review", "-", "--class", "external_communication", "--surface", "email", "--json"],
        input=TEXT,
    )
    assert result.exit_code == 0, result.output
    record = json.loads(result.output)
    assert record["verdict"] == "PASS"
    assert record["project_id"] is None
    assert {f["role"] for f in record["findings"]} == {"cmo", "cro"}


def test_cli_review_invalid_class_fails_cleanly(engine, tmp_path, monkeypatch):
    text_file = tmp_path / "post.txt"
    text_file.write_text(TEXT, encoding="utf-8")
    monkeypatch.setattr("kompany.interfaces.cli._get_engine", lambda config=None: engine)
    result = runner.invoke(
        cli_app,
        ["review", str(text_file), "--class", "bogus", "--surface", "x"],
    )
    assert result.exit_code != 0
    assert "deliverable class" in result.output.lower()


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


@pytest.fixture
def client(engine, monkeypatch):
    monkeypatch.setattr(api, "_engine", engine)
    return TestClient(api.app)


def test_rest_review_persists_record_and_ledger(engine, project, client):
    before = _side_effect_counts(engine)
    resp = client.post("/reviews", json={
        "text": TEXT,
        "deliverable_class": "published_content",
        "surface": "landing",
        "project_id": project.id,
    })
    assert resp.status_code == 200, resp.text
    record = resp.json()
    assert record["verdict"] == "PASS"
    assert record["roles"] == ["cmo", "cv"]
    assert record["content_hash"] == hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
    assert record["cost_usd"] > 0
    assert record["findings"]

    assert client.get(f"/reviews/{record['id']}").json() == record
    listed = client.get("/reviews", params={"project_id": project.id, "verdict": "PASS"})
    assert listed.status_code == 200
    assert [r["id"] for r in listed.json()] == [record["id"]]

    ai_rows = _ai_rows(engine)
    assert len(ai_rows) == 2
    assert all(r["project_id"] == project.id for r in ai_rows)
    assert -sum(float(r["amount"]) for r in ai_rows) == pytest.approx(record["cost_usd"])
    assert _side_effect_counts(engine) == before


def test_rest_review_hold_and_hash_invalidation(engine, project, client):
    hold_text = "No defects.\nHOLD"
    _stub_provider(engine, hold_text)
    held = client.post("/reviews", json={
        "text": TEXT,
        "deliverable_class": "published_content",
        "surface": "x",
        "project_id": project.id,
    })
    assert held.status_code == 200, held.text
    record = held.json()
    assert record["verdict"] == "HOLD"
    assert any(f["verdict"] == "HOLD" for f in record["findings"])
    # A HOLD blocks nothing; it simply does not certify the text.
    check = client.post("/reviews/check", json={"text": TEXT, "project_id": project.id})
    assert check.status_code == 200
    assert check.json()["passed"] is False

    # Re-review the same text with passing reviewers: now certified.
    _stub_provider(engine, "No defects.\nPASS")
    passed = client.post("/reviews", json={
        "text": TEXT,
        "deliverable_class": "published_content",
        "surface": "x",
        "project_id": project.id,
    })
    assert passed.status_code == 200, passed.text
    passed_record = passed.json()
    assert passed_record["verdict"] == "PASS"
    check = client.post("/reviews/check", json={
        "text": TEXT,
        "deliverable_class": "published_content",
        "surface": "x",
        "project_id": project.id,
    })
    assert check.json()["passed"] is True
    assert check.json()["review"]["id"] == passed_record["id"]

    # Changed text changes the hash; the old PASS no longer matches.
    changed = client.post("/reviews/check", json={
        "text": EDITED,
        "deliverable_class": "published_content",
        "surface": "x",
        "project_id": project.id,
    })
    assert changed.status_code == 200
    assert changed.json()["passed"] is False
    assert changed.json()["content_hash"] != passed_record["content_hash"]
    assert changed.json()["review"] is None

    # Re-reviewing the edited text produces a fresh record with the new hash.
    fresh = client.post("/reviews", json={
        "text": EDITED,
        "deliverable_class": "published_content",
        "surface": "x",
        "project_id": project.id,
    }).json()
    assert fresh["verdict"] == "PASS"
    assert fresh["content_hash"] == hashlib.sha256(EDITED.encode("utf-8")).hexdigest()
    assert fresh["id"] != passed_record["id"]
    assert client.post("/reviews/check", json={
        "text": EDITED, "surface": "x", "project_id": project.id,
    }).json()["passed"] is True


def test_rest_review_validation_errors(engine, client):
    assert client.post("/reviews", json={
        "text": TEXT, "deliverable_class": "bogus", "surface": "x",
    }).status_code == 400
    assert client.post("/reviews", json={
        "text": TEXT, "deliverable_class": "published_content", "surface": " ",
    }).status_code == 400
    assert client.post("/reviews", json={
        "text": TEXT, "deliverable_class": "published_content",
        "surface": "x", "project_id": "missing-project",
    }).status_code == 400
    assert client.get("/reviews/rev-missing").status_code == 404


# ---------------------------------------------------------------------------
# SDK
# ---------------------------------------------------------------------------


def test_sdk_reviews_namespace(engine, project):
    from kompany.interfaces.sdk import Kompany

    sdk = Kompany.__new__(Kompany)
    sdk._engine = engine

    record = sdk.reviews.review(
        TEXT, "published_content", "medium", project_id=project.id
    )
    assert record["verdict"] == "PASS"
    assert sdk.reviews.get(record["id"]) == record
    assert sdk.reviews.list(project_id=project.id) == [record]
    assert sdk.reviews.check(TEXT, project_id=project.id)["passed"] is True
    assert sdk.reviews.check(EDITED, project_id=project.id)["passed"] is False
    assert _side_effect_counts(engine)["tasks"] == 0

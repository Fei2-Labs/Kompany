"""Metered external judgment through the tool registry (issue #95).

All provider traffic is replaced by a recorded fixture response — no live
TypeSafe key or network call is used in tests.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from kompany.core import external_judgment as ej
from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from kompany.integrations import typesafe_judgment
from kompany.state.models import Project, ProjectType

FIXTURES = Path(__file__).with_name("fixtures")
REQUEST_FIXTURE = FIXTURES / "typesafe_systemone_request.json"
RESPONSE_FIXTURE = FIXTURES / "typesafe_systemone_response.json"
EXPECTED_COST = 120 * typesafe_judgment.PRICE_PER_MTOK_USD / 1_000_000.0
SECRET = "test-key-not-a-real-secret"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture()
def engine():
    engine = KompanyEngine()
    engine.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    return engine


@pytest.fixture()
def recorded(monkeypatch):
    """Replace the single network seam with the recorded response."""
    request = _load(REQUEST_FIXTURE)
    response = _load(RESPONSE_FIXTURE)
    calls: list[tuple[dict, str]] = []

    def fake_send(payload, api_key, **kwargs):
        calls.append((copy.deepcopy(payload), api_key))
        return copy.deepcopy(response)

    monkeypatch.setattr(typesafe_judgment, "send_request", fake_send)
    return {"request": request, "response": response, "calls": calls}


def _call(engine, *, task_id="task-1", questions=None, state=None):
    request = _load(REQUEST_FIXTURE)
    return ej.run_judgment(
        engine,
        "p1",
        questions if questions is not None else request["questions"],
        state if state is not None else request["state"],
        task_id=task_id,
        requested_by="cli",
    )


def _tool_cost_rows(engine) -> list[dict]:
    rows = engine.db.execute(
        "SELECT * FROM ledger WHERE category = 'tool_cost' ORDER BY id"
    ).fetchall()
    return [dict(row) for row in rows]


# --- registry -----------------------------------------------------------------


def test_tool_is_registered_and_connection_tracks_credential(engine):
    rows = {row["name"]: row for row in engine.tools_list()}
    tool = rows["judgment.judge"]
    assert tool["side_effect"] == "spend"
    assert tool["paid"] is True
    assert tool["providers"][0]["integration_id"] == "typesafe_judgment"
    assert tool["connected"] is False
    integration = {
        row["integration_id"]: row for row in engine.integrations_list()
    }["typesafe_judgment"]
    assert integration["required_credentials"] == ["typesafe_api_key"]
    assert integration["connected"] is False

    engine.credentials.set("typesafe_api_key", SECRET)
    rows = {row["name"]: row for row in engine.tools_list()}
    assert rows["judgment.judge"]["connected"] is True


# --- one call: typed answers + one ledger entry --------------------------------


def test_one_call_returns_typed_answers_and_books_actual_cost(
    engine, recorded
):
    engine.credentials.set("typesafe_api_key", SECRET)
    result = _call(engine, task_id="task-42")

    assert result["ok"] is True
    assert result["status"] == "completed"
    assert result["provider"] == "typesafe"
    assert result["model"] == "jev-1.14.0"
    assert result["project_id"] == "p1"
    assert result["task_id"] == "task-42"

    tone = result["answers"]["tone"]
    assert tone["type"] == "choice"
    assert tone["value"] == "calm"
    assert tone["probabilities"]["calm"] == 0.8
    assert tone["confidence"] == 0.8

    urgency = result["answers"]["urgency"]
    assert urgency["type"] == "score"
    assert urgency["value"] == 1.7
    assert urgency["probabilities"]["2"] == 0.8
    assert urgency["legend"]["2"] == "Needs attention today"

    billing = result["answers"]["billing"]
    assert billing["type"] == "noul"
    assert billing["value"] == 0.98
    assert billing["probabilities"]["true"] == 0.98
    assert billing["probabilities"]["false"] == pytest.approx(0.02)

    assert result["usage"] == {"input_tokens": 120, "output_tokens": 12}
    assert result["cost_usd"] == pytest.approx(EXPECTED_COST)
    assert result["spent_usd"] == pytest.approx(EXPECTED_COST)

    # The request body sent to the provider matches the recorded fixture.
    assert len(recorded["calls"]) == 1
    sent_payload, sent_key = recorded["calls"][0]
    assert sent_key == SECRET
    assert sent_payload == recorded["request"]

    rows = _tool_cost_rows(engine)
    assert len(rows) == 1
    row = rows[0]
    assert row["project_id"] == "p1"
    assert row["amount"] == pytest.approx(-EXPECTED_COST)
    assert "Judgment: typesafe jev-1.14.0" in row["description"]
    assert "task task-42" in row["description"]
    events = [e["event_type"] for e in engine.audit.recent(50)]
    assert "judgment.completed" in events


# --- failures are surfaced, nothing fabricated --------------------------------


def test_missing_credential_is_surfaced_and_books_nothing(engine, monkeypatch):
    monkeypatch.setattr(
        typesafe_judgment,
        "send_request",
        lambda *a, **k: pytest.fail("provider must not be called without a key"),
    )
    result = _call(engine)

    assert result["ok"] is False
    assert result["status"] == "failed"
    assert "typesafe_api_key" in result["detail"]
    assert "answers" not in result
    assert _tool_cost_rows(engine) == []
    assert "judgment.failed" in [e["event_type"] for e in engine.audit.recent(20)]


def test_provider_error_is_surfaced_and_books_nothing(engine, monkeypatch):
    engine.credentials.set("typesafe_api_key", SECRET)

    def boom(payload, api_key, **kwargs):
        raise ej.ProviderError("TypeSafe API error (HTTP 500): upstream exploded")

    monkeypatch.setattr(typesafe_judgment, "send_request", boom)
    result = _call(engine)

    assert result["ok"] is False
    assert result["status"] == "failed"
    assert "HTTP 500" in result["detail"]
    assert "answers" not in result
    assert _tool_cost_rows(engine) == []


def test_invalid_provider_response_is_failure_not_fabrication(
    engine, monkeypatch
):
    engine.credentials.set("typesafe_api_key", SECRET)
    monkeypatch.setattr(
        typesafe_judgment,
        "send_request",
        lambda payload, api_key, **kwargs: {
            "model": "jev-1.14.0",
            "answers": {},
            "usage": {"output_tokens": 3},
        },
    )
    result = _call(engine)

    assert result["ok"] is False
    assert "usage.input_tokens" in result["detail"]
    assert "answers" not in result
    assert _tool_cost_rows(engine) == []


def test_provider_http_error_message_never_contains_the_key(monkeypatch):
    import io
    import urllib.error
    import urllib.request

    def failing_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            500,
            "server error",
            {},
            io.BytesIO(b'{"detail": "temporary outage"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)
    with pytest.raises(ej.ProviderError) as caught:
        typesafe_judgment.send_request({"model": "jev-latest"}, SECRET)
    message = str(caught.value)
    assert "HTTP 500" in message
    assert "temporary outage" in message
    assert SECRET not in message


# --- per-project budget cap + approval card -----------------------------------


def test_over_cap_call_creates_approval_card_and_approve_books_actual_cost(
    engine, recorded
):
    engine.credentials.set("typesafe_api_key", SECRET)
    ej.set_project_judgment_cap(engine, "p1", 0.000000001)

    result = _call(engine, task_id="task-cap")
    assert result["ok"] is True
    assert result["status"] == "pending_approval"
    assert result["approval_id"]
    assert result["estimated_cost_usd"] > result["cap_usd"]
    assert _tool_cost_rows(engine) == []  # nothing ran or was booked yet
    assert recorded["calls"] == []

    pending = engine.inbox()
    assert len(pending) == 1
    card = pending[0]
    assert card["id"] == result["approval_id"]
    assert card["action_type"] == "tool_action"
    assert card["payload"]["tool_name"] == "judgment.judge"
    assert card["payload"]["task_id"] == "task-cap"
    assert card["payload"]["estimated_cost_usd"] > result["cap_usd"]

    approved = engine.approve_request(card["id"], actor=Actor("dashboard"))
    assert approved["effect"]["status"] == "executed"
    assert approved["tool_result"]["ok"] is True
    assert approved["tool_result"]["answers"]["tone"]["value"] == "calm"
    assert len(recorded["calls"]) == 1

    rows = _tool_cost_rows(engine)
    assert len(rows) == 1
    assert rows[0]["project_id"] == "p1"
    assert rows[0]["amount"] == pytest.approx(-EXPECTED_COST)

    # Re-approve is idempotent: no second execution and no second ledger row.
    again = engine.approve_request(card["id"], actor=Actor("dashboard"))
    assert again["effect"]["status"] == "already_applied"
    assert len(recorded["calls"]) == 1
    assert len(_tool_cost_rows(engine)) == 1


def test_per_project_cap_overrides_setting_and_can_be_read(engine, tmp_path):
    default = ej.project_judgment_cap_usd(engine, "p1")
    assert default == pytest.approx(0.05)

    out = ej.set_project_judgment_cap(engine, "p1", 0.25)
    assert out == {"project_id": "p1", "cap_usd": 0.25}
    assert ej.project_judgment_cap_usd(engine, "p1") == pytest.approx(0.25)

    with pytest.raises(ValueError, match="Unknown project"):
        ej.set_project_judgment_cap(engine, "missing", 1.0)
    with pytest.raises(ValueError, match="cap_usd"):
        ej.set_project_judgment_cap(engine, "p1", -1)

    # YAML can set the company-wide default cap.
    from kompany.config.settings import KompanySettings

    cfg = tmp_path / "config.yaml"
    cfg.write_text("judgment_budget_cap_usd: 0.2\n", encoding="utf-8")
    assert KompanySettings.load(str(cfg)).judgment_budget_cap_usd == pytest.approx(0.2)


def test_over_cap_approval_failure_stays_reapprovable(engine, monkeypatch):
    engine.credentials.set("typesafe_api_key", SECRET)
    ej.set_project_judgment_cap(engine, "p1", 0.000000001)

    def boom(payload, api_key, **kwargs):
        raise ej.ProviderError("TypeSafe request failed: URLError: offline")

    monkeypatch.setattr(typesafe_judgment, "send_request", boom)
    parked = _call(engine)
    card_id = parked["approval_id"]

    failed = engine.approve_request(card_id, actor=Actor("dashboard"))
    assert failed["effect"]["status"] == "failed"
    assert "offline" in failed["tool_result"]["detail"]
    assert engine.approvals.get(card_id).payload.get("effect_applied") is not True
    assert _tool_cost_rows(engine) == []


# --- CLI / REST / SDK surfaces ------------------------------------------------


def test_cli_rest_and_sdk_expose_judgment(engine, recorded, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    import kompany.interfaces.api as api_mod
    import kompany.interfaces.cli_parts.judge as cli_judge_mod
    from kompany.interfaces.cli import app as cli_app
    from kompany.interfaces.sdk import Kompany

    engine.credentials.set("typesafe_api_key", SECRET)
    request = _load(REQUEST_FIXTURE)
    questions = request["questions"]
    state = request["state"]

    # CLI
    qpath = tmp_path / "questions.json"
    spath = tmp_path / "state.json"
    qpath.write_text(json.dumps(questions), encoding="utf-8")
    spath.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(cli_judge_mod, "_get_engine", lambda config=None: engine)
    cli_result = CliRunner().invoke(
        cli_app,
        [
            "judge",
            "--project",
            "p1",
            "--questions",
            str(qpath),
            "--state",
            str(spath),
            "--task-id",
            "task-cli",
            "--json",
        ],
    )
    assert cli_result.exit_code == 0, cli_result.output
    assert '"status": "completed"' in cli_result.output
    assert '"calm"' in cli_result.output

    # REST
    monkeypatch.setattr(api_mod, "_engine", engine)
    with TestClient(api_mod.app) as client:
        rest = client.post(
            "/judgment",
            json={
                "project_id": "p1",
                "questions": questions,
                "state": state,
                "task_id": "task-rest",
            },
        )
        assert rest.status_code == 200, rest.text
        body = rest.json()
        assert body["ok"] is True
        assert body["answers"]["billing"]["value"] == 0.98
        assert body["task_id"] == "task-rest"

        cap = client.post("/judgment/cap/p1", json={"cap_usd": 0.25})
        assert cap.status_code == 200
        assert cap.json()["cap_usd"] == 0.25
        got = client.get("/judgment/cap/p1")
        assert got.status_code == 200
        assert got.json()["cap_usd"] == 0.25

    # SDK
    sdk = Kompany.__new__(Kompany)
    sdk._engine = engine
    sdk_out = sdk.judge("p1", questions, state, task_id="task-sdk")
    assert sdk_out["ok"] is True
    assert sdk_out["answers"]["urgency"]["value"] == 1.7
    assert sdk.set_judgment_cap("p1", 0.5)["cap_usd"] == 0.5
    assert sdk.judgment_cap("p1")["cap_usd"] == 0.5

    # Every successful call booked exactly one actual-cost ledger row.
    assert len(_tool_cost_rows(engine)) == 3

    # A missing credential is a failure on every surface, not an answer.
    engine.credentials.delete("typesafe_api_key")
    with TestClient(api_mod.app) as client:
        missing = client.post(
            "/judgment",
            json={"project_id": "p1", "questions": questions, "state": state},
        )
        assert missing.status_code == 400
        assert missing.json()["ok"] is False
        assert "typesafe_api_key" in missing.json()["detail"]
    failed_cli = CliRunner().invoke(
        cli_app,
        [
            "judge",
            "--project",
            "p1",
            "--questions",
            str(qpath),
            "--state",
            str(spath),
            "--json",
        ],
    )
    assert failed_cli.exit_code == 1
    assert "typesafe_api_key" in failed_cli.output
    assert len(_tool_cost_rows(engine)) == 3

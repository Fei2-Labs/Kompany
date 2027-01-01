"""Explicit cash on hand (#213): storage, engine, API, CLI and status wiring.

Invented data only.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.interfaces.cli import app as cli_app
from kompany.state.cash import (
    clear_cash_position,
    get_cash_position,
    set_cash_position,
)
from kompany.state.database import Database
from kompany.state.targets import CompanyTargets, compose_summary


@pytest.fixture
def db(tmp_path) -> Database:
    return Database(tmp_path)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    return KompanyEngine()


def test_unset_cash_is_unknown(db: Database) -> None:
    pos = get_cash_position(db)
    assert pos.balance is None
    assert pos.basis == "unknown"
    assert pos.source is None


def test_set_get_clear_round_trip(db: Database) -> None:
    saved = set_cash_position(db, 1234.56)
    assert saved.balance == pytest.approx(1234.56)
    assert saved.basis == "cash"
    assert saved.source == "manual"
    assert saved.updated_at
    loaded = get_cash_position(db)
    assert loaded.balance == pytest.approx(1234.56)
    assert loaded.source == "manual"
    clear_cash_position(db)
    assert get_cash_position(db).balance is None
    assert get_cash_position(db).basis == "unknown"


def test_negative_cash_allowed_and_sources_validated(db: Database) -> None:
    saved = set_cash_position(db, -25.5, source="bank")
    assert saved.balance == pytest.approx(-25.5)
    assert saved.source == "bank"
    with pytest.raises(ValueError):
        set_cash_position(db, 10.0, source="magic")
    with pytest.raises(ValueError):
        set_cash_position(db, float("nan"))
    with pytest.raises(ValueError):
        set_cash_position(db, float("inf"))


def test_corrupt_cash_row_reads_as_unknown(db: Database) -> None:
    db.execute(
        "INSERT INTO company_config (key, value) VALUES ('cash.position', 'not-json')"
    )
    db.commit()
    assert get_cash_position(db).balance is None


def test_engine_cash_methods_audit_and_summary(engine) -> None:
    assert engine.get_cash_balance() is None
    assert "cash on hand unknown" in engine._compose_targets_summary()

    engine.initialize_company("Example Co", 1000.0)
    engine.set_cash_balance(2500.0)
    assert engine.get_cash_balance() == pytest.approx(2500.0)

    rows = engine.db.execute(
        "SELECT event_type FROM audit_log WHERE event_type = 'finance.cash_balance_set'"
    ).fetchall()
    assert len(rows) == 1
    summary = engine._compose_targets_summary()
    assert "cash on hand $2,500.00" in summary
    assert "unknown" not in summary

    engine.clear_cash_balance()
    assert engine.get_cash_balance() is None


def test_compose_summary_unknown_cash_does_not_use_ledger() -> None:
    out = compose_summary(
        CompanyTargets(revenue_target=1000.0),
        cash=None,
        cash_basis="unknown",
    )
    assert "cash on hand unknown" in out


def test_api_cash_and_status_fields(engine, monkeypatch) -> None:
    monkeypatch.setattr(api, "_engine", engine)
    engine.initialize_company("Example Co", 500.0)
    client = TestClient(api.app)

    status = client.get("/status").json()
    assert status["balance"] == pytest.approx(500.0)
    assert status["ledger_balance"] == pytest.approx(500.0)
    assert status["cash_balance"] is None
    assert status["cash_basis"] == "unknown"
    assert status["cash_source"] is None

    cash = client.get("/cash").json()
    assert cash["cash_balance"] is None
    assert cash["ledger_balance"] == pytest.approx(500.0)
    assert cash["cash_basis"] == "unknown"

    put = client.put("/cash", json={"balance": 1200.5, "source": "manual"})
    assert put.status_code == 200
    body = put.json()
    assert body["cash_balance"] == pytest.approx(1200.5)
    assert body["cash_basis"] == "cash"
    assert body["cash_source"] == "manual"
    assert body["ledger_balance"] == pytest.approx(500.0)

    status = client.get("/status").json()
    assert status["cash_balance"] == pytest.approx(1200.5)
    assert status["cash_basis"] == "cash"
    assert status["cash_source"] == "manual"

    assert client.put("/cash", json={"balance": 1.0, "source": "magic"}).status_code == 422

    cleared = client.delete("/cash")
    assert cleared.status_code == 200
    assert cleared.json()["cash_balance"] is None
    assert cleared.json()["cash_basis"] == "unknown"


def test_cli_cash_show_set_clear(engine, monkeypatch) -> None:
    monkeypatch.setattr("kompany.interfaces.cli._get_engine", lambda config=None: engine)
    runner = CliRunner()

    show = runner.invoke(cli_app, ["cash", "show", "--json"])
    assert show.exit_code == 0, show.output
    assert json.loads(show.output)["cash_basis"] == "unknown"

    set_result = runner.invoke(cli_app, ["cash", "set", "2500", "--json"])
    assert set_result.exit_code == 0, set_result.output
    payload = json.loads(set_result.output)
    assert payload["cash_balance"] == pytest.approx(2500.0)
    assert payload["cash_basis"] == "cash"
    assert engine.get_cash_balance() == pytest.approx(2500.0)

    cleared = runner.invoke(cli_app, ["cash", "clear", "--json"])
    assert cleared.exit_code == 0, cleared.output
    assert json.loads(cleared.output)["cash_basis"] == "unknown"

    bad = runner.invoke(cli_app, ["cash", "set", "10", "--source", "magic"])
    assert bad.exit_code != 0

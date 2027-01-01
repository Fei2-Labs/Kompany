"""Per-project revenue targets across CLI, REST and status surfaces.

All fixtures are fictional (Alpha Digital / Beta Shop, generic source names).
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.interfaces.cli import app as cli_app
from kompany.state.models import LedgerCategory, Project, ProjectType
from kompany.state.targets import CompanyTargets, get_targets, set_targets


def _row(e, project_id, amount, ts, *, source=None, approved_by="auto",
         external_id=None):
    e.ledger.record(
        amount=amount, description="fixture", category=LedgerCategory.INCOME,
        project_id=project_id, approved_by=approved_by, source=source,
        external_id=external_id, timestamp=ts,
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    monkeypatch.setattr(api, "_engine", e)
    monkeypatch.setattr("kompany.interfaces.cli._get_engine", lambda config=None: e)
    e.projects.create(Project(
        id="proja", name="Alpha Digital", type=ProjectType.REVENUE,
        target_amount=500.0, funded_amount=50.0,
    ))
    e.projects.create(Project(
        id="projb", name="Beta Shop", type=ProjectType.REVENUE,
        target_amount=900.0, funded_amount=100.0,
    ))
    e.initialize_company("Demo Co", 50.0)
    # Project A: counts only its explicit product_sales source. Other channel
    # rows on A (woocommerce / amazon / b2b_invoice) must never count into A.
    _row(e, "proja", 300.0, "2027-01-05 10:00:00", source="product_sales",
         external_id="a1")
    _row(e, "proja", 100.0, "2027-02-10 10:00:00", source="product_sales")
    _row(e, "proja", 25.0, "2027-01-06 10:00:00", source="product_sales",
         approved_by="master")  # founder capital excluded
    _row(e, "proja", 250.0, "2027-01-15 10:00:00", source="woocommerce")
    _row(e, "proja", 150.0, "2027-01-16 10:00:00", source="amazon")
    _row(e, "proja", 500.0, "2027-01-17 10:00:00", source="b2b_invoice")
    # Project B: shop + Amazon in 2027 Q1; B2B and December excluded.
    _row(e, "projb", 200.0, "2027-01-10 10:00:00", source="woocommerce",
         external_id="b1")
    _row(e, "projb", 150.0, "2027-01-11 10:00:00", source="amazon")
    _row(e, "projb", 500.0, "2027-01-12 10:00:00", source="b2b_invoice")
    _row(e, "projb", 400.0, "2026-12-20 10:00:00", source="woocommerce")
    return e


@pytest.fixture
def client(world):
    return TestClient(api.app)


A_BODY = {
    "name": "Alpha 2027",
    "owner": "cfo",
    "amount": 1000.0,
    "currency": "EUR",
    "starts_at": "2027-01-01",
    "deadline": "2027-03-31",
    "revenue_scope": {
        "kind": "net_income",
        "sources": {"include": ["product_sales"], "exclude": []},
    },
}
B_BODY = {
    "name": "Beta Q1",
    "owner": "coo",
    "amount": 2000.0,
    "currency": "EUR",
    "starts_at": "2027-01-01",
    "deadline": "2027-03-31",
    "revenue_scope": {
        "kind": "net_income",
        "sources": {
            "include": ["woocommerce", "amazon"],
            "exclude": ["b2b_invoice"],
        },
    },
}


def test_status_explicit_no_project_target_before_any_target(world, client):
    body = client.get("/status").json()
    assert body["project_targets"] == []
    assert body["project_targets_state"] == "no_project_target"
    # Legacy company-target keys keep their shape and meaning.
    assert body["sales_revenue"] == pytest.approx(2550.0)  # all non-master income
    assert body["revenue_target"] == 0.0
    assert body["revenue_progress_pct"] is None


def test_rest_set_list_get_delete_and_status_array(world, client):
    r = client.put("/project-targets/proja", json=A_BODY)
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["project_id"] == "proja"
    assert a["project_name"] == "Alpha Digital"
    assert a["amount"] == 1000.0 and a["currency"] == "EUR"
    assert a["current_revenue"] == pytest.approx(400.0)
    assert a["progress_pct"] == pytest.approx(40.0)
    assert a["starts_at"] == "2027-01-01T00:00:00"
    assert a["deadline"] == "2027-03-31T23:59:59"
    assert a["owner"] == "cfo"
    assert a["revenue_scope"] == {
        "kind": "net_income",
        "sources": {"include": ["product_sales"], "exclude": []},
    }

    r = client.put("/project-targets/projb", json=B_BODY)
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["current_revenue"] == pytest.approx(350.0)
    assert b["progress_pct"] == pytest.approx(17.5)

    listed = client.get("/project-targets").json()
    assert listed["project_targets_state"] == "configured"
    assert [row["project_id"] for row in listed["project_targets"]] == ["proja", "projb"]
    by_id = {row["project_id"]: row for row in listed["project_targets"]}
    assert by_id["proja"]["progress_pct"] == pytest.approx(40.0)
    assert by_id["projb"]["progress_pct"] == pytest.approx(17.5)

    assert client.get("/project-targets/proja").json()["current_revenue"] == pytest.approx(400.0)
    missing = client.get("/project-targets/missing")
    assert missing.status_code == 404
    assert "no_project_target" in missing.json()["detail"]

    status = client.get("/status").json()
    rows = {row["project_id"]: row for row in status["project_targets"]}
    required = {
        "project_id", "project_name", "amount", "currency", "current_revenue",
        "progress_pct", "starts_at", "deadline", "owner", "revenue_scope",
    }
    assert required <= set(rows["proja"])
    assert rows["proja"]["current_revenue"] == pytest.approx(400.0)
    assert rows["projb"]["current_revenue"] == pytest.approx(350.0)
    assert status["project_targets_state"] == "configured"

    deleted = client.delete("/project-targets/proja").json()
    assert deleted == {"project_id": "proja", "deleted": True, "state": "no_project_target"}
    assert client.delete("/project-targets/proja").json()["deleted"] is False

    audit = world.db.execute(
        "SELECT event_type FROM audit_log WHERE event_type LIKE 'project_target.%' ORDER BY id"
    ).fetchall()
    assert [r["event_type"] for r in audit] == [
        "project_target.set", "project_target.set", "project_target.deleted",
    ]


def test_rest_validation_and_currency_and_unknown_project(world, client):
    bad_scope = {**A_BODY, "revenue_scope": {"kind": "net_income", "sources": {"include": None}}}
    assert client.put("/project-targets/proja", json=bad_scope).status_code == 422
    usd = {**A_BODY, "currency": "USD"}
    r = client.put("/project-targets/proja", json=usd)
    assert r.status_code == 422 and "no implicit FX" in r.json()["detail"]
    assert client.put("/project-targets/ghost", json=A_BODY).status_code == 404
    bad_amount = {**A_BODY, "amount": 0}
    assert client.put("/project-targets/proja", json=bad_amount).status_code == 422
    # Explicit currency: omitted or malformed rejected.
    no_currency = {k: v for k, v in A_BODY.items() if k != "currency"}
    assert client.put("/project-targets/proja", json=no_currency).status_code == 422
    assert client.put("/project-targets/proja", json={**A_BODY, "currency": "EURO"}).status_code == 422


def test_project_surfaces_keep_envelope_and_revenue_target_separate(world, client):
    r = client.put("/project-targets/proja", json=A_BODY)
    assert r.status_code == 200

    rows = {p["id"]: p for p in client.get("/projects").json()}
    assert rows["proja"]["target_amount"] == 500.0
    assert rows["proja"]["funded_amount"] == 50.0
    assert rows["proja"]["revenue_target_state"] == "configured"
    assert rows["proja"]["revenue_target"]["amount"] == 1000.0
    assert rows["proja"]["revenue_target"]["current_revenue"] == pytest.approx(400.0)
    assert rows["projb"]["revenue_target"] is None
    assert rows["projb"]["revenue_target_state"] == "no_project_target"

    detail = client.get("/projects/proja").json()
    assert detail["target_amount"] == 500.0
    assert detail["revenue"]["funded"] == 50.0
    assert detail["revenue_target"]["progress_pct"] == pytest.approx(40.0)
    assert client.get("/projects/projb").json()["revenue_target_state"] == "no_project_target"


def test_cli_set_list_show_delete_and_legacy_target_unchanged(world, monkeypatch):
    runner = CliRunner()
    set_args = [
        "target-project", "set", "projb",
        "--name", "Beta Q1", "--owner", "coo",
        "--amount", "2000", "--currency", "EUR",
        "--starts-at", "2027-01-01", "--deadline", "2027-03-31",
        "--revenue-model", "net_income",
        "--include-sources", "woocommerce,amazon",
        "--exclude-sources", "b2b_invoice", "--json",
    ]
    res = runner.invoke(cli_app, set_args)
    assert res.exit_code == 0, res.output
    view = json.loads(res.stdout)
    assert view["current_revenue"] == pytest.approx(350.0)
    assert view["progress_pct"] == pytest.approx(17.5)
    assert view["revenue_scope"]["sources"]["include"] == ["woocommerce", "amazon"]
    assert view["revenue_scope"]["sources"]["exclude"] == ["b2b_invoice"]

    res = runner.invoke(cli_app, ["target-project", "list", "--json"])
    assert res.exit_code == 0
    assert [v["project_id"] for v in json.loads(res.stdout)] == ["projb"]
    res = runner.invoke(cli_app, ["target-project", "list"])
    assert res.exit_code == 0 and "Beta Shop" in res.stdout

    res = runner.invoke(cli_app, ["target-project", "show", "projb", "--json"])
    assert res.exit_code == 0
    assert json.loads(res.stdout)["project_id"] == "projb"

    res = runner.invoke(cli_app, ["target-project", "show", "proja"])
    assert res.exit_code == 1
    assert "no_project_target" in res.stdout
    res = runner.invoke(cli_app, ["target-project", "show", "proja", "--json"])
    assert json.loads(res.stdout) == {
        "project_id": "proja", "state": "no_project_target", "revenue_target": None,
    }

    res = runner.invoke(cli_app, ["target-project", "delete", "projb", "--json"])
    assert res.exit_code == 0 and json.loads(res.stdout)["deleted"] is True
    res = runner.invoke(cli_app, ["target-project", "delete", "projb", "--json"])
    assert json.loads(res.stdout)["deleted"] is False

    # Legacy company-target command still works unchanged.
    res = runner.invoke(cli_app, ["target", "show", "--json"])
    assert res.exit_code == 0
    legacy = json.loads(res.stdout)
    assert set(legacy) == {"founder", "proposal", "agreed", "review_thread_id"}
    assert legacy["founder"]["revenue_target"] == 0.0


def test_cli_set_requires_explicit_definition_and_rejects_currency(world):
    runner = CliRunner()
    base = [
        "target-project", "set", "proja",
        "--name", "Alpha 2027", "--owner", "cfo",
        "--amount", "1000", "--currency", "EUR",
        "--starts-at", "2027-01-01", "--deadline", "2027-03-31",
        "--revenue-model", "net_income",
    ]
    # No source mode passed: explicit choice is required.
    assert runner.invoke(cli_app, base).exit_code != 0
    # Both source modes at once rejected.
    assert runner.invoke(cli_app, base + ["--all-sources", "--include-sources", "amazon"]).exit_code != 0
    # Missing --currency rejected by Typer.
    assert runner.invoke(cli_app, [
        "target-project", "set", "proja", "--name", "n", "--owner", "o",
        "--amount", "10", "--starts-at", "2027-01-01", "--deadline", "2027-03-31",
        "--revenue-model", "net_income", "--all-sources",
    ]).exit_code != 0
    # Unknown revenue model rejected with a clear error.
    bad_model = runner.invoke(cli_app, [
        *base[:-2], "--revenue-model", "gross_income", "--all-sources",
    ])
    assert bad_model.exit_code != 0
    # Non-company currency refused (no implicit FX).
    usd = runner.invoke(cli_app, [
        *base[:-2], "--currency", "USD", "--revenue-model", "net_income", "--all-sources",
    ])
    assert usd.exit_code == 1 and "no implicit FX" in usd.stdout


def test_cli_projects_and_project_and_status_render_targets(world, monkeypatch):
    runner = CliRunner()
    res = runner.invoke(cli_app, ["status", "--json"])
    assert res.exit_code == 0
    assert json.loads(res.stdout)["project_targets_state"] == "no_project_target"
    res = runner.invoke(cli_app, ["status"])
    assert res.exit_code == 0 and "no per-project target" in res.stdout
    res = runner.invoke(cli_app, ["projects"])
    assert "no per-project target" in " ".join(res.stdout.split())

    # A: only the explicit new-product source; B: shop + Amazon, no B2B.
    res = runner.invoke(cli_app, ["target-project", "set", "proja",
                                  "--name", "Alpha 2027", "--owner", "cfo",
                                  "--amount", "1000", "--currency", "EUR",
                                  "--starts-at", "2027-01-01",
                                  "--deadline", "2027-03-31",
                                  "--revenue-model", "net_income",
                                  "--include-sources", "product_sales"])
    assert res.exit_code == 0, res.output
    res = runner.invoke(cli_app, ["target-project", "set", "projb",
                                  "--name", "Beta Q1", "--owner", "coo",
                                  "--amount", "2000", "--currency", "EUR",
                                  "--starts-at", "2027-01-01",
                                  "--deadline", "2027-03-31",
                                  "--revenue-model", "net_income",
                                  "--include-sources", "woocommerce,amazon",
                                  "--exclude-sources", "b2b_invoice"])
    assert res.exit_code == 0, res.output

    res = runner.invoke(cli_app, ["projects", "--json"])
    rows = {p["id"]: p for p in json.loads(res.stdout)}
    assert rows["proja"]["revenue_target"]["progress_pct"] == pytest.approx(40.0)
    assert rows["projb"]["revenue_target"]["progress_pct"] == pytest.approx(17.5)
    assert rows["proja"]["target_amount"] == 500.0  # envelope untouched
    res = runner.invoke(cli_app, ["projects"])
    flat = " ".join(res.stdout.split())
    assert res.exit_code == 0
    assert "no per-project target" not in flat
    assert "40.0%" in flat and "17.5%" in flat

    res = runner.invoke(cli_app, ["project", "proja", "--json"])
    payload = json.loads(res.stdout)
    assert payload["revenue_target"]["current_revenue"] == pytest.approx(400.0)
    assert payload["revenue_target"]["revenue_scope"]["sources"]["include"] == ["product_sales"]
    assert payload["revenue"]["funded"] == 50.0
    res = runner.invoke(cli_app, ["project", "proja"])
    flat_detail = " ".join(res.stdout.split())
    assert "Revenue target:" in flat_detail and "Budget envelope:" in flat_detail
    assert "Alpha 2027" in flat_detail

    res = runner.invoke(cli_app, ["status", "--json"])
    status = json.loads(res.stdout)
    assert status["project_targets_state"] == "configured"
    assert len(status["project_targets"]) == 2
    res = runner.invoke(cli_app, ["status"])
    flat_status = " ".join(res.stdout.split())
    assert "Target · Alpha Digital" in flat_status
    assert "400.00 / 1000.00 EUR (40.0%)" in flat_status
    assert "350.00 / 2000.00 EUR (17.5%)" in flat_status


def test_status_company_legacy_fields_unchanged_and_labelled_company_wide(world, client):
    set_targets(world.db, CompanyTargets(revenue_target=2000.0, source="founder"))
    assert get_targets(world.db).revenue_target == 2000.0
    assert client.put("/project-targets/proja", json=A_BODY).status_code == 200
    assert client.put("/project-targets/projb", json=B_BODY).status_code == 200
    status = client.get("/status").json()
    # Existing company keys still carry their old meaning (all non-master income).
    assert status["revenue_target"] == 2000.0
    total = status["sales_revenue"]
    assert total == pytest.approx(2550.0)
    assert status["revenue_progress_pct"] == round(total / 2000.0 * 100, 1)
    # Per-project progress uses only its own scope/period, not the company total.
    rows = {r["project_id"]: r for r in status["project_targets"]}
    assert rows["proja"]["progress_pct"] == pytest.approx(40.0)
    assert rows["projb"]["progress_pct"] == pytest.approx(17.5)

    # CLI status labels the legacy mixed number company-wide when project
    # targets exist, so the old 128%-like figure is never read as A/B progress.
    runner = CliRunner()
    res = runner.invoke(cli_app, ["status"])
    assert res.exit_code == 0, res.output
    flat = " ".join(res.stdout.split())
    assert "Sales Revenue (company-wide)" in flat
    assert "128%" in flat
    assert "400.00 / 1000.00 EUR (40.0%)" in flat
    assert "350.00 / 2000.00 EUR (17.5%)" in flat

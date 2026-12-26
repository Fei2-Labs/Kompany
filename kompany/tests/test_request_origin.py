"""HTTP requests are recorded by what they carry.

Without a dashboard token, a local browser request that also carries a token
is recorded as a token caller, not as a local browser. Acknowledging a system
alert over HTTP keeps the system as resolver and records who asked.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from tests.approval_cards import audit_rows, file_card, status

BASE = "http://127.0.0.1:8000"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.web_dashboard_token = ""
    monkeypatch.setattr(api, "_engine", e)
    return e


@pytest.fixture
def client(engine):
    return TestClient(api.app, base_url=BASE, client=("127.0.0.1", 51000))


@pytest.mark.parametrize("extra", [{"headers": {"Authorization": "Bearer example-token"}},
                                   {"params": {"token": "example-token"}}])
def test_a_token_in_a_local_request_makes_it_a_token_caller(engine, client, extra):
    aid = file_card(engine, "system_alert")
    headers = {"Origin": BASE, **extra.get("headers", {})}
    r = client.post(f"/approvals/{aid}/approve", json={}, headers=headers, params=extra.get("params", {}))
    assert r.status_code == 403
    assert status(engine, aid) == "pending"
    rows = [d for d in audit_rows(engine, "approval.refused") if d.get("approval_id") == aid]
    assert rows[0]["entrance"] == "api"


def test_alert_acknowledged_over_http_records_who_asked(engine, client):
    r = client.post("/alerts", json={"source": "example:source", "title": "Example alert", "message": "made-up"},
                    headers={"Origin": BASE})
    assert r.status_code == 200, r.text
    aid = r.json()["id"]
    r = client.post("/alerts/example:source/resolve", headers={"Origin": BASE})
    assert r.status_code == 200, r.text
    card = engine.approvals.get(aid)
    assert card.resolved_by == "system"
    row = [d for d in audit_rows(engine, "approval.approved") if d.get("approval_id") == aid][0]
    assert row["entrance"] == "system"
    assert row["initiated_by"]["entrance"] == "dashboard-local"

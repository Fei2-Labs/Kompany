"""Sales revenue booking (#138): idempotent per order, refunds, visibility."""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.state.models import Project, ProjectType


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    monkeypatch.setattr(api, "_engine", e)
    e.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE,
                              target_amount=100.0))
    e.initialize_company("Co", 50.0)
    return e


def _audit(e, event):
    return e.db.execute(
        "SELECT detail FROM audit_log WHERE event_type = ?", (event,)
    ).fetchall()


def test_book_is_idempotent_and_audited(world):
    e = world
    a = e.book_revenue("p1", 30.0, "order 1", "ord-1", source="shopify")
    b = e.book_revenue("p1", 30.0, "order 1", "ord-1", source="shopify")
    assert a["created"] is True and b["created"] is False
    assert a["entry"]["id"] == b["entry"]["id"]
    assert e.ledger.get_balance() == pytest.approx(80.0)
    assert len(_audit(e, "ledger.revenue")) == 1
    assert "shopify" in _audit(e, "ledger.revenue")[0]["detail"]
    assert a["entry"]["source"] == "shopify" and a["entry"]["category"] == "income"
    assert a["budget"]["revenue"] == pytest.approx(30.0)
    assert a["budget"]["net"] == pytest.approx(30.0)


def test_foreign_currency_and_occurred_at(world):
    e = world
    r = e.book_revenue("p1", 9.2, "usd sale", "o2", currency="usd",
                       original_amount=10.0, occurred_at="2026-01-05T10:00:00+02:00")
    row = r["entry"]
    assert row["currency"] == "USD" and row["original_amount"] == 10.0
    assert row["timestamp"] == "2026-01-05 08:00:00"
    with pytest.raises(ValueError):
        e.book_revenue("p1", 1.0, "x", "o3", occurred_at="yesterday")


def test_validation(world):
    e = world
    with pytest.raises(ValueError):
        e.book_revenue("p1", 0, "x", "o")
    with pytest.raises(ValueError):
        e.book_revenue("nope", 1, "x", "o")
    with pytest.raises(ValueError):
        e.book_revenue("p1", 1, "x", "  ")


def test_refund_links_order_and_nets(world):
    e = world
    e.book_revenue("p1", 40.0, "o", "ord-1")
    r = e.refund_revenue("p1", "ord-1", amount=15.0, refund_id="r1")
    assert r["entry"]["amount"] == -15.0 and r["entry"]["refund_of"] == "ord-1"
    assert r["entry"]["category"] == "income"
    again = e.refund_revenue("p1", "ord-1", amount=15.0, refund_id="r1")
    assert again["created"] is False
    full = e.refund_revenue("p1", "ord-1", refund_id="r2")  # remaining 25
    assert full["entry"]["amount"] == -25.0
    with pytest.raises(ValueError):
        e.refund_revenue("p1", "ord-1", amount=1.0, refund_id="r3")
    with pytest.raises(ValueError):
        e.refund_revenue("p1", "missing")
    assert e.project_budget("p1")["revenue_net"] == pytest.approx(0.0)
    assert e.ledger.get_balance() == pytest.approx(50.0)
    assert len(_audit(e, "ledger.refund")) == 2


def test_refund_exceeding_order_rejected(world):
    e = world
    e.book_revenue("p1", 10.0, "o", "ord-1")
    with pytest.raises(ValueError):
        e.refund_revenue("p1", "ord-1", amount=11.0)


def test_same_order_id_on_two_projects_is_distinct(world):
    e = world
    e.projects.create(Project(id="p2", name="B", type=ProjectType.REVENUE))
    assert e.book_revenue("p1", 5.0, "o", "x")["created"]
    assert e.book_revenue("p2", 5.0, "o", "x")["created"]


def test_revenue_counts_toward_target_and_excludes_capital(world):
    e = world
    e.book_revenue("p1", 30.0, "o", "a")
    e.refund_revenue("p1", "a", amount=10.0)
    assert e.ledger.revenue_in_window(7) == pytest.approx(20.0)
    assert e.ledger.total_sales_revenue() == pytest.approx(20.0)  # 50 capital excluded
    from kompany.core.status_ops import build_status
    assert build_status(e)["sales_revenue"] == pytest.approx(20.0)


def test_spend_and_net(world):
    e = world
    e.fund_project("p1", 20.0)
    e.book_revenue("p1", 30.0, "o", "a")
    b = e.record_project_expense("p1", 5.0, "fees")
    assert b["spent"] == 5.0 and b["remaining"] == 15.0  # revenue does not refill
    assert b["net"] == pytest.approx(25.0)


def test_doctor_ledger_check_passes(world):
    e = world
    e.book_revenue("p1", 30.0, "o", "a")
    e.refund_revenue("p1", "a", amount=5.0)
    from kompany.core.doctor_checks import check_ledger
    assert check_ledger(e)["status"] == "ok"


def test_concurrent_bookings_keep_balance_and_single_row(world):
    e = world
    results = []

    def go(i):
        results.append(e.book_revenue("p1", 1.0, "o", "same")["created"])
        e.book_revenue("p1", 1.0, "o", f"u{i}")

    ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results.count(True) == 1
    assert e.ledger.get_balance() == pytest.approx(50.0 + 1 + 8)
    from kompany.core.doctor_checks import check_ledger
    assert check_ledger(e)["status"] == "ok"


def test_rest_and_mcp(world):
    e = world
    c = TestClient(api.app)
    body = {"amount": 12.0, "description": "d", "external_id": "r1"}
    r = c.post("/projects/p1/revenue", json=body)
    assert r.status_code == 200 and r.json()["created"] is True
    assert c.post("/projects/p1/revenue", json=body).json()["created"] is False
    assert c.post("/projects/zzz/revenue", json=body).status_code == 404
    assert c.post("/projects/p1/revenue", json={**body, "amount": -1}).status_code == 422
    rf = c.post("/projects/p1/revenue/refund", json={"external_id": "r1", "amount": 2.0})
    assert rf.status_code == 200 and rf.json()["entry"]["amount"] == -2.0
    assert c.post("/projects/p1/revenue/refund", json={"external_id": "no"}).status_code == 404
    assert c.get("/projects/p1").json()["revenue"]["revenue_net"] == pytest.approx(10.0)

    from kompany.interfaces.mcp_dispatch.dispatcher import dispatch_tool
    from kompany.interfaces.mcp_server import TOOLS
    assert any(t.name == "kompany_book_revenue" for t in TOOLS)
    out = dispatch_tool(e, "kompany_book_revenue",
                        {"project_id": "p1", "amount": 3, "description": "m", "external_id": "m1"})
    assert out["created"] is True and out["entry"]["source"] == "mcp"
    out = dispatch_tool(e, "kompany_book_revenue",
                        {"project_id": "p1", "external_id": "m1", "refund": True})
    assert out["entry"]["amount"] == -3.0
    assert "error" in dispatch_tool(e, "kompany_book_revenue",
                                    {"project_id": "p1", "external_id": "n"})


def test_cli_revenue_and_visibility(world, monkeypatch):
    e = world
    from kompany.interfaces import cli
    import kompany.interfaces.cli_parts.common as common
    monkeypatch.setattr(common, "_get_engine", lambda config=None: e)
    for mod in ("projects", "control"):
        monkeypatch.setattr(f"kompany.interfaces.cli_parts.{mod}._get_engine",
                            lambda config=None: e)
    runner = CliRunner()
    args = ["revenue", "p1", "25", "sale", "--external-id", "c1", "--source", "gumroad"]
    r = runner.invoke(cli.app, args)
    assert r.exit_code == 0, r.output
    assert "Booked" in r.output
    r2 = runner.invoke(cli.app, args)
    assert "already booked" in r2.output
    assert e.ledger.get_balance() == pytest.approx(75.0)
    rr = runner.invoke(cli.app, ["revenue", "p1", "0", "refund", "--external-id", "c1", "--refund"])
    assert rr.exit_code == 0 and "Refunded" in rr.output
    assert runner.invoke(cli.app, ["revenue", "zzz", "1", "x", "--external-id", "q"]).exit_code == 1
    runner.invoke(cli.app, args)  # no-op, already booked
    assert "Revenue" in runner.invoke(cli.app, ["budgets"]).output
    proj = runner.invoke(cli.app, ["project", "p1"])
    assert "Revenue:" in proj.output and "Progress:" in proj.output

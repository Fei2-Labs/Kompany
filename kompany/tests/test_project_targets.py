"""Per-project revenue targets: model, storage, revenue scope and progress.

All fixtures are fictional (projects Alpha Digital / Beta Shop, generic source
names). The 2027 Q1 target period matches the owner-approved shape without
using any real amounts or ids.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from kompany.core.engine import KompanyEngine
from kompany.state.database import Database
from kompany.state.models import Project, ProjectType
from kompany.state.project_targets import (
    ProjectRevenueScope,
    ProjectTarget,
    RevenueSourceRule,
    delete_project_target,
    evaluate_project_target,
    get_project_target,
    list_evaluated_project_targets,
    list_project_targets,
    project_target_fields,
    project_target_revenue,
    set_project_target,
)
from kompany.state.targets import CompanyTargets, clear_targets, get_targets, set_targets


def _scope(include=None, exclude=()):
    return ProjectRevenueScope(
        kind="net_income",
        sources=RevenueSourceRule(include=include, exclude=list(exclude)),
    )


def _target(project_id="proja", amount=1000.0, *, include=None, exclude=(),
            name="Alpha 2027", owner="cfo"):
    return ProjectTarget(
        project_id=project_id,
        name=name,
        owner=owner,
        amount=amount,
        currency="EUR",
        starts_at="2027-01-01",
        deadline="2027-03-31",
        revenue_scope=_scope(include, exclude),
    )


def _db(tmp_path) -> Database:
    db = Database(tmp_path)
    db.execute(
        "INSERT INTO projects (id, name, type, status) VALUES (?, ?, 'revenue', 'active')",
        ("proja", "Alpha Digital"),
    )
    db.execute(
        "INSERT INTO projects (id, name, type, status) VALUES (?, ?, 'revenue', 'active')",
        ("projb", "Beta Shop"),
    )
    db.commit()
    return db


def _row(db, project_id, amount, ts, *, source=None, approved_by="auto",
         external_id=None, refund_of=None, category="income", reverses_id=None):
    db.execute(
        """INSERT INTO ledger
           (timestamp, amount, balance_after, description, category, project_id,
            approved_by, source, external_id, refund_of, reverses_id)
           VALUES (?, ?, 0.0, 'fixture', ?, ?, ?, ?, ?, ?, ?)""",
        (ts, amount, category, project_id, approved_by, source,
         external_id, refund_of, reverses_id),
    )
    db.commit()


def _world(tmp_path, monkeypatch) -> KompanyEngine:
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.projects.create(Project(
        id="proja", name="Alpha Digital", type=ProjectType.REVENUE,
        target_amount=500.0, funded_amount=50.0,
    ))
    e.projects.create(Project(
        id="projb", name="Beta Shop", type=ProjectType.REVENUE,
        target_amount=900.0, funded_amount=100.0,
    ))
    e.initialize_company("Demo Co", 50.0)
    return e


# ---------------------------------------------------------------------------
# Model validation — explicit fields, no silent defaults
# ---------------------------------------------------------------------------


def test_target_round_trip_and_bound_normalisation():
    t = _target()
    assert t.starts_at == "2027-01-01T00:00:00"
    assert t.deadline == "2027-03-31T23:59:59"
    parsed = ProjectTarget.model_validate_json(t.model_dump_json())
    assert parsed == t
    assert parsed.revenue_scope.sources.include is None
    assert parsed.revenue_scope.sources.exclude == []


def test_revenue_scope_requires_explicit_fields():
    with pytest.raises(ValidationError):
        ProjectRevenueScope(kind="net_income")  # no sources
    with pytest.raises(ValidationError):
        RevenueSourceRule(include=None)  # exclude missing
    with pytest.raises(ValidationError):
        RevenueSourceRule(exclude=[])  # include missing
    with pytest.raises(ValidationError):
        ProjectRevenueScope(sources=RevenueSourceRule(include=None, exclude=[]))  # kind
    with pytest.raises(ValidationError):
        ProjectRevenueScope(
            kind="gross_income",
            sources=RevenueSourceRule(include=None, exclude=[]),
        )


def test_target_requires_every_field_and_rejects_typos():
    base = _target().model_dump()
    for missing in ("name", "owner", "amount", "currency", "starts_at",
                    "deadline", "revenue_scope", "project_id"):
        payload = dict(base)
        payload.pop(missing)
        with pytest.raises(ValidationError):
            ProjectTarget.model_validate(payload)
    with pytest.raises(ValidationError):
        ProjectTarget.model_validate({**base, "curreny": "EUR"})


def test_source_rules_normalise_and_validate():
    rule = RevenueSourceRule(include=[" WooCommerce ", "AMAZON"], exclude=["b2b_invoice"])
    assert rule.include == ["woocommerce", "amazon"]
    assert rule.exclude == ["b2b_invoice"]
    with pytest.raises(ValidationError):
        RevenueSourceRule(include=[], exclude=[])
    with pytest.raises(ValidationError):
        RevenueSourceRule(include=["shop"], exclude=["shop"])
    with pytest.raises(ValidationError):
        RevenueSourceRule(include=["shop", "SHOP"], exclude=[])
    with pytest.raises(ValidationError):
        RevenueSourceRule(include=["  "], exclude=[])


def test_amount_currency_name_owner_and_period_validation():
    with pytest.raises(ValidationError):
        _target(amount=0)
    with pytest.raises(ValidationError):
        _target(amount=-5)
    with pytest.raises(ValidationError):
        ProjectTarget(**{**_target().model_dump(), "currency": "EURO"})
    with pytest.raises(ValidationError):
        ProjectTarget(**{**_target().model_dump(), "currency": ""})
    with pytest.raises(ValidationError):
        ProjectTarget(**{**_target().model_dump(), "name": "  "})
    with pytest.raises(ValidationError):
        ProjectTarget(**{**_target().model_dump(), "owner": ""})
    with pytest.raises(ValidationError):
        ProjectTarget(**{**_target().model_dump(), "starts_at": "2027-03-31",
                         "deadline": "2027-01-01"})
    with pytest.raises(ValidationError):
        ProjectTarget(**{**_target().model_dump(), "starts_at": "2027-01-01T00:00:00",
                         "deadline": "2027-01-01T00:00:00"})  # equal rejected
    with pytest.raises(ValidationError):
        ProjectTarget(**{**_target().model_dump(), "deadline": "tomorrow"})


def test_currency_uppercased_and_aware_bounds_convert_to_utc():
    t = ProjectTarget(
        project_id="proja", name="n", owner="o", amount=10.0, currency="eur",
        starts_at="2026-01-01T01:00:00+02:00",
        deadline="2026-01-02T00:00:00Z",
        revenue_scope=_scope(),
    )
    assert t.currency == "EUR"
    assert t.starts_at == "2025-12-31T23:00:00"
    assert t.deadline == "2026-01-02T00:00:00"


# ---------------------------------------------------------------------------
# Storage: company_config project_targets.<project_id>, safe defaults
# ---------------------------------------------------------------------------


def test_absent_keys_mean_no_project_target(tmp_path):
    db = _db(tmp_path)
    assert get_project_target(db, "proja") is None
    assert list_project_targets(db) == []
    assert list_evaluated_project_targets(db) == []
    assert project_target_fields(db, "proja") == {
        "revenue_target": None,
        "revenue_target_state": "no_project_target",
    }


def test_set_get_list_delete_round_trip_and_upsert(tmp_path):
    db = _db(tmp_path)
    t = _target()
    set_project_target(db, t)
    assert get_project_target(db, "proja") == t
    assert list_project_targets(db) == [t]
    fields = project_target_fields(db, "proja")
    assert fields["revenue_target_state"] == "configured"
    assert fields["revenue_target"]["project_id"] == "proja"

    updated = _target(amount=1500.0)
    set_project_target(db, updated)
    assert get_project_target(db, "proja").amount == 1500.0
    assert len(list_project_targets(db)) == 1

    assert delete_project_target(db, "proja") is True
    assert delete_project_target(db, "proja") is False
    assert get_project_target(db, "proja") is None


def test_set_rejects_unknown_project(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="Unknown project"):
        set_project_target(db, _target(project_id="nope"))


def test_corrupt_row_is_skipped_not_crashing(tmp_path):
    db = _db(tmp_path)
    set_project_target(db, _target())
    db.execute(
        "INSERT INTO company_config (key, value) VALUES ('project_targets.projb', '{bad')"
    )
    db.commit()
    assert [t.project_id for t in list_project_targets(db)] == ["proja"]
    assert get_project_target(db, "projb") is None


def test_legacy_company_targets_and_clear_untouched(tmp_path):
    db = _db(tmp_path)
    set_targets(db, CompanyTargets(initial_budget=50.0, revenue_target=5000.0,
                                   source="founder"))
    set_project_target(db, _target())
    assert get_targets(db).revenue_target == 5000.0
    clear_targets(db)
    assert get_targets(db).revenue_target == 0.0
    # clear_targets is company-target scoped; project targets live under their own keys.
    assert get_project_target(db, "proja") is not None


# ---------------------------------------------------------------------------
# Revenue definition + progress (fictional projects A and B)
# ---------------------------------------------------------------------------


def _seed_two_projects(db, *, refund_ts=None, refund_amount=0.0,
                       refund_project="projb", refund_source="woocommerce",
                       refund_of="b-wc-1"):
    # Project A (new digital product): only the explicit product_sales source
    # counts; woocommerce/amazon/b2b_invoice rows on A must never count.
    _row(db, "proja", 300.0, "2027-01-05 10:00:00", source="product_sales",
         external_id="a-1")
    _row(db, "proja", 100.0, "2027-02-10 10:00:00", source="product_sales")
    _row(db, "proja", 50.0, "2026-12-20 10:00:00", source="product_sales")  # Dec
    _row(db, "proja", 25.0, "2027-01-06 10:00:00", source="product_sales",
         approved_by="master")  # founder capital
    _row(db, "proja", -40.0, "2027-01-07 10:00:00", category="expense",
         source="product_sales")  # not income
    for amount, ts, source in (
        (250.0, "2027-01-15 10:00:00", "woocommerce"),
        (150.0, "2027-01-16 10:00:00", "amazon"),
        (500.0, "2027-01-17 10:00:00", "b2b_invoice"),
    ):
        _row(db, "proja", amount, ts, source=source)
    # Project B (shop): shop + Amazon count; B2B and manual excluded; Dec outside.
    _row(db, "projb", 200.0, "2027-01-10 10:00:00", source="woocommerce",
         external_id="b-wc-1")
    _row(db, "projb", 150.0, "2027-01-11 10:00:00", source="amazon")
    _row(db, "projb", 500.0, "2027-01-12 10:00:00", source="b2b_invoice")
    _row(db, "projb", 400.0, "2026-12-20 10:00:00", source="woocommerce",
         external_id="b-dec-1")
    _row(db, "projb", 100.0, "2027-01-15 10:00:00", source="manual")
    if refund_ts is not None:
        _row(db, refund_project, refund_amount, refund_ts, source=refund_source,
             refund_of=refund_of)


def _a_target():
    return _target("proja", 1000.0, include=["product_sales"], exclude=[])


def _b_target():
    return _target("projb", 2000.0, include=["woocommerce", "amazon"],
                   exclude=["b2b_invoice"], name="Beta Q1")


def test_project_a_and_b_count_only_their_own_scoped_revenue(tmp_path):
    db = _db(tmp_path)
    _seed_two_projects(db)
    set_project_target(db, _a_target())
    set_project_target(db, _b_target())

    rows = {v["project_id"]: v for v in list_evaluated_project_targets(db)}
    assert rows["proja"]["current_revenue"] == pytest.approx(400.0)
    assert rows["proja"]["progress_pct"] == pytest.approx(40.0)
    assert rows["projb"]["current_revenue"] == pytest.approx(350.0)
    assert rows["projb"]["progress_pct"] == pytest.approx(17.5)
    # Separate percentages; no combined company figure is used for either.
    assert rows["proja"]["amount"] == 1000.0
    assert rows["projb"]["amount"] == 2000.0
    assert rows["proja"]["project_name"] == "Alpha Digital"
    assert rows["projb"]["name"] == "Beta Q1"
    assert rows["proja"]["revenue_scope"]["sources"]["include"] == ["product_sales"]
    assert rows["projb"]["revenue_scope"]["sources"] == {
        "include": ["woocommerce", "amazon"],
        "exclude": ["b2b_invoice"],
    }


def test_exclude_only_b2b_keeps_other_sources(tmp_path):
    db = _db(tmp_path)
    _seed_two_projects(db)
    b = _target("projb", 2000.0, include=None, exclude=["b2b_invoice"])
    rev = project_target_revenue(db, b)
    # 200 + 150 + 100 manual = 450; 500 B2B excluded, December outside period.
    assert rev["net"] == pytest.approx(450.0)


def test_refund_in_period_reduces_progress(tmp_path):
    db = _db(tmp_path)
    _seed_two_projects(db, refund_ts="2027-02-01 10:00:00", refund_amount=-50.0)
    rev = project_target_revenue(db, _b_target())
    assert rev["gross"] == pytest.approx(350.0)
    assert rev["refunded"] == pytest.approx(50.0)
    assert rev["net"] == pytest.approx(300.0)
    view = evaluate_project_target(db, _b_target())
    assert view["progress_pct"] == pytest.approx(15.0)


def test_refund_outside_period_does_not_move_progress(tmp_path):
    db = _db(tmp_path)
    _seed_two_projects(db, refund_ts="2027-04-01 10:00:00", refund_amount=-30.0)
    assert project_target_revenue(db, _b_target())["net"] == pytest.approx(350.0)


def test_refund_on_other_project_does_not_move_b(tmp_path):
    db = _db(tmp_path)
    _seed_two_projects(db, refund_ts="2027-02-01 10:00:00", refund_amount=-20.0,
                       refund_project="proja", refund_source="product_sales",
                       refund_of="a-1")
    assert project_target_revenue(db, _b_target())["net"] == pytest.approx(350.0)
    assert project_target_revenue(db, _a_target())["net"] == pytest.approx(380.0)


def test_in_period_refund_of_pre_period_sale_reduces_progress(tmp_path):
    db = _db(tmp_path)
    _seed_two_projects(db)
    _row(db, "projb", -60.0, "2027-01-20 10:00:00", source="woocommerce",
         refund_of="b-dec-1")
    rev = project_target_revenue(db, _b_target())
    assert rev["gross"] == pytest.approx(350.0)
    assert rev["refunded"] == pytest.approx(60.0)
    assert rev["net"] == pytest.approx(290.0)


def test_period_boundaries_are_inclusive(tmp_path):
    db = _db(tmp_path)
    _row(db, "proja", 1.0, "2026-12-31 23:59:59", source="product_sales")
    _row(db, "proja", 10.0, "2027-01-01 00:00:00", source="product_sales")
    _row(db, "proja", 100.0, "2027-03-31 23:59:59", source="product_sales")
    _row(db, "proja", 1000.0, "2027-04-01 00:00:00", source="product_sales")
    t = _a_target()
    assert t.starts_at == "2027-01-01T00:00:00"
    assert t.deadline == "2027-03-31T23:59:59"
    assert project_target_revenue(db, t)["net"] == pytest.approx(110.0)


def test_explicit_datetime_bounds_inclusive_to_the_second(tmp_path):
    db = _db(tmp_path)
    _row(db, "proja", 1.0, "2027-01-01 11:59:59", source="product_sales")
    _row(db, "proja", 10.0, "2027-01-01 12:00:00", source="product_sales")
    _row(db, "proja", 100.0, "2027-01-02 00:00:00", source="product_sales")
    _row(db, "proja", 1000.0, "2027-01-02 00:00:01", source="product_sales")
    t = ProjectTarget(
        project_id="proja", name="n", owner="o", amount=1000.0, currency="EUR",
        starts_at="2027-01-01T12:00:00", deadline="2027-01-02T00:00:00",
        revenue_scope=_scope(include=["product_sales"]),
    )
    assert project_target_revenue(db, t)["net"] == pytest.approx(110.0)


def test_founder_capital_excluded_and_reversal_counts_in_original_period(tmp_path):
    db = _db(tmp_path)
    _row(db, "proja", 100.0, "2027-01-10 10:00:00", source="product_sales",
         external_id="sale-1")
    _row(db, "proja", 50.0, "2027-01-11 10:00:00", source="product_sales",
         approved_by="master")  # capital
    # Reversal row points at sale-1 (id 1): counts in the original's period/source.
    _row(db, "proja", -30.0, "2027-05-01 10:00:00", category="income",
         external_id="rev-1", reverses_id=1)
    rev = project_target_revenue(db, _a_target())
    assert rev["gross"] == pytest.approx(70.0)
    assert rev["refunded"] == pytest.approx(0.0)
    assert rev["net"] == pytest.approx(70.0)


def test_engine_set_currency_check_audit_and_views(tmp_path, monkeypatch):
    e = _world(tmp_path, monkeypatch)
    from kompany.core.status_ops import build_status

    assert e.settings.currency == "EUR"
    status0 = build_status(e)
    assert status0["project_targets"] == []
    assert status0["project_targets_state"] == "no_project_target"

    a = e.set_project_target(_target("proja", 1000.0))
    assert a["project_id"] == "proja"
    assert a["progress_pct"] == 0.0
    assert e.get_project_target("proja")["project_name"] == "Alpha Digital"
    assert e.list_project_targets()[0]["project_id"] == "proja"
    rows = e.db.execute(
        "SELECT event_type, detail FROM audit_log WHERE event_type = 'project_target.set'"
    ).fetchall()
    assert len(rows) == 1 and '"project_id": "proja"' in rows[0]["detail"]

    usd = ProjectTarget(**{**_target("projb").model_dump(), "currency": "USD"})
    with pytest.raises(ValueError, match="no implicit FX"):
        e.set_project_target(usd)
    with pytest.raises(ValueError, match="Unknown project"):
        e.set_project_target(_target("missing"))

    assert e.delete_project_target("proja") is True
    assert e.delete_project_target("proja") is False
    deleted = e.db.execute(
        "SELECT COUNT(*) AS c FROM audit_log WHERE event_type = 'project_target.deleted'"
    ).fetchone()
    assert deleted["c"] == 1

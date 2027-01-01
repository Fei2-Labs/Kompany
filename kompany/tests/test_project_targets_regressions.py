"""Regression tests for the Codex review findings on PR #214.

1. A sourceless refund reversed by a reversal row keeps the refunded order's
   source (include and exclude rules).
2. Reversal sign classification matches ``Ledger.revenue_for_project``:
   reversing a sale lowers gross; reversing a refund lowers refunded.
3. Source rules match ledger sources case-insensitively.
Plus the owner revenue rules: project A counts ONLY its explicit new-product
source (never channel sources), project B counts woocommerce + amazon only.
All fixtures are fictional and use generic source names.
"""

from __future__ import annotations

import pytest

from kompany.state.database import Database
from kompany.state.ledger import Ledger
from kompany.state.project_targets import (
    ProjectRevenueScope,
    ProjectTarget,
    RevenueSourceRule,
    project_target_revenue,
)


def _db(tmp_path) -> Database:
    db = Database(tmp_path)
    for pid, name in (("proja", "Alpha Digital"), ("projb", "Beta Shop")):
        db.execute(
            "INSERT INTO projects (id, name, type, status) VALUES (?, ?, 'revenue', 'active')",
            (pid, name),
        )
    db.commit()
    return db


def _row(db, amount, ts, *, project_id="projb", source=None, approved_by="auto",
         external_id=None, refund_of=None, reverses_id=None):
    db.execute(
        """INSERT INTO ledger
           (timestamp, amount, balance_after, description, category, project_id,
            approved_by, source, external_id, refund_of, reverses_id)
           VALUES (?, ?, 0.0, 'fixture', 'income', ?, ?, ?, ?, ?, ?)""",
        (ts, amount, project_id, approved_by, source, external_id,
         refund_of, reverses_id),
    )
    db.commit()


def _target(project_id="projb", amount=1000.0, *, include=None, exclude=(),
            starts_at="2027-01-01", deadline="2027-03-31"):
    return ProjectTarget(
        project_id=project_id,
        name="Fixture target",
        owner="cfo",
        amount=amount,
        currency="EUR",
        starts_at=starts_at,
        deadline=deadline,
        revenue_scope=ProjectRevenueScope(
            kind="net_income",
            sources=RevenueSourceRule(include=include, exclude=list(exclude)),
        ),
    )


def test_sourceless_refund_reversal_inherits_source_for_include_and_exclude(tmp_path):
    db = _db(tmp_path)
    _row(db, 100.0, "2027-01-10 10:00:00", source="woocommerce",
         external_id="order-1")  # id 1: sale
    _row(db, -30.0, "2027-02-01 10:00:00", source=None,
         refund_of="order-1")  # id 2: sourceless refund
    _row(db, 30.0, "2027-02-10 10:00:00", source=None,
         reverses_id=2)  # id 3: reversal of the refund

    include = _target(include=["woocommerce"], deadline="2027-12-31")
    included = project_target_revenue(db, include)
    assert included["gross"] == pytest.approx(100.0)
    assert included["refunded"] == pytest.approx(0.0)
    assert included["net"] == pytest.approx(100.0)

    exclude = _target(include=None, exclude=["woocommerce"], deadline="2027-12-31")
    excluded = project_target_revenue(db, exclude)
    assert excluded == {"gross": 0.0, "refunded": 0.0, "net": 0.0}


def test_reversal_of_sale_lowers_gross_like_ledger_revenue_for_project(tmp_path):
    db = _db(tmp_path)
    _row(db, 100.0, "2027-01-10 10:00:00", source="woocommerce",
         external_id="order-1")  # id 1: sale
    _row(db, -30.0, "2027-01-15 10:00:00", source=None,
         reverses_id=1)  # id 2: reversal of the sale

    rev = project_target_revenue(db, _target(deadline="2027-12-31"))
    assert rev["gross"] == pytest.approx(70.0)
    assert rev["refunded"] == pytest.approx(0.0)
    assert rev["net"] == pytest.approx(70.0)

    ledger_rev = Ledger(db).revenue_for_project("projb")
    assert rev["gross"] == pytest.approx(ledger_rev["gross"])
    assert rev["refunded"] == pytest.approx(ledger_rev["refunded"])
    assert rev["net"] == pytest.approx(ledger_rev["net"])


def test_reversal_of_refund_lowers_refunded_like_ledger_revenue_for_project(tmp_path):
    db = _db(tmp_path)
    _row(db, 100.0, "2027-01-10 10:00:00", source="woocommerce",
         external_id="order-1")  # id 1: sale
    _row(db, -30.0, "2027-02-01 10:00:00", source="woocommerce",
         refund_of="order-1")  # id 2: refund
    _row(db, 30.0, "2027-02-10 10:00:00", source=None,
         reverses_id=2)  # id 3: reversal of the refund

    rev = project_target_revenue(db, _target(deadline="2027-12-31"))
    assert rev["gross"] == pytest.approx(100.0)
    assert rev["refunded"] == pytest.approx(0.0)
    assert rev["net"] == pytest.approx(100.0)

    ledger_rev = Ledger(db).revenue_for_project("projb")
    assert rev["gross"] == pytest.approx(ledger_rev["gross"])
    assert rev["refunded"] == pytest.approx(ledger_rev["refunded"])
    assert rev["net"] == pytest.approx(ledger_rev["net"])


def test_source_rules_match_ledger_sources_case_insensitively(tmp_path):
    db = _db(tmp_path)
    _row(db, 40.0, "2027-01-10 10:00:00", source="WooCommerce")
    _row(db, 60.0, "2027-01-11 10:00:00", source="AMAZON")
    _row(db, 25.0, "2027-01-12 10:00:00", source="woocommerce")

    lower = _target(include=["woocommerce"])
    assert project_target_revenue(db, lower)["net"] == pytest.approx(65.0)
    # The caller's spelling is normalised too, so the same rule matches.
    mixed = _target(include=["WooCommerce"])
    assert project_target_revenue(db, mixed)["net"] == pytest.approx(65.0)
    excluded = _target(include=None, exclude=["WooCommerce"])
    assert project_target_revenue(db, excluded)["net"] == pytest.approx(60.0)


def test_project_a_counts_only_explicit_new_product_source(tmp_path):
    db = _db(tmp_path)
    for amount, ts, source in (
        (250.0, "2027-01-15 10:00:00", "woocommerce"),
        (150.0, "2027-01-16 10:00:00", "amazon"),
        (500.0, "2027-01-17 10:00:00", "b2b_invoice"),
    ):
        _row(db, amount, ts, project_id="proja", source=source)

    a = _target(project_id="proja", include=["product_sales"])
    # No product_sales row exists yet: A stays 0 even with channel rows on A.
    assert project_target_revenue(db, a)["net"] == 0.0

    _row(db, 75.0, "2027-01-20 10:00:00", project_id="proja", source="product_sales")
    assert project_target_revenue(db, a)["net"] == pytest.approx(75.0)


def test_project_b_counts_shop_and_amazon_only_in_q1_period(tmp_path):
    db = _db(tmp_path)
    _row(db, 200.0, "2027-01-10 10:00:00", source="woocommerce")
    _row(db, 150.0, "2027-01-11 10:00:00", source="amazon")
    _row(db, 500.0, "2027-01-12 10:00:00", source="b2b_invoice")
    _row(db, 400.0, "2026-12-20 10:00:00", source="woocommerce")
    _row(db, 100.0, "2027-01-15 10:00:00", source="manual")
    _row(db, 70.0, "2027-04-01 00:00:00", source="amazon")

    b = _target(include=["woocommerce", "amazon"], exclude=["b2b_invoice"])
    rev = project_target_revenue(db, b)
    assert rev["net"] == pytest.approx(350.0)
    assert b.currency == "EUR"
    assert b.starts_at == "2027-01-01T00:00:00"
    assert b.deadline == "2027-03-31T23:59:59"

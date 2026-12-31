"""Estimator rules from the #211 design. Invented data only."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from kompany.core.task_timing import NO_MEASUREMENT_TEXT, estimate_task
from kompany.state.database import Database
from kompany.state.timing_store import TimingStore


def _add(
    store: TimingStore,
    *,
    task_type="code-fix",
    size_class=None,
    minutes=10.0,
    basis="measured",
    end_state="done",
    wait_unclear=0,
    span_date="2026-12-01",
    started_at=None,
    ended_at=None,
    subject_kind="external",
    subject_id=None,
):
    started = started_at or f"{span_date}T09:00:00+00:00"
    ended = ended_at
    if ended is None and end_state == "done":
        ended = f"{span_date}T09:{int(minutes):02d}:00+00:00" if minutes < 60 else None
    cur = store.conn.execute(
        """INSERT INTO timing_spans
           (subject_kind, subject_id, task_type, size_class, span_date,
            started_at, ended_at, minutes, end_state, origin, basis, wait_unclear)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'engine', ?, ?)""",
        (
            subject_kind, subject_id, task_type, size_class, span_date,
            started, ended, None if minutes is None else float(minutes),
            end_state, basis, wait_unclear,
        ),
    )
    store.conn.commit()
    return int(cur.lastrowid)


@pytest.fixture
def store(tmp_path):
    db = Database(tmp_path)
    s = TimingStore.open(db.db_path)
    yield s
    s.close()


def test_no_rows_says_no_measurement_yet_and_no_number(store):
    est = estimate_task(store, "code-fix", as_of="2026-12-31")
    assert est["suggested_minutes"] is None
    assert est["n_rows"] == 0
    assert est["no_data"] is True
    assert est["basis_text"] == NO_MEASUREMENT_TEXT
    assert est["earliest_date"] is None
    assert "180 days" in est["window_text"]


def test_one_to_four_rows_give_median_count_and_low_data(store):
    for m in (1.4, 2.0, 2.9):
        _add(store, minutes=m)
    est = estimate_task(store, "code-fix", as_of="2026-12-31")
    assert est["suggested_minutes"] == 2.0
    assert est["n_rows"] == 3
    assert est["low_data"] is True
    assert "median 2.0 min" in est["basis_text"]
    assert "n=3" in est["basis_text"]
    assert "low data" in est["basis_text"]
    assert est["earliest_date"] == "2026-12-01"
    assert est["group_used"] == "type"


def test_bound_rows_are_counted_separately_not_in_median(store):
    for m in (2.0, 3.0):
        _add(store, minutes=m)
    _add(store, minutes=1.0, basis="bound")
    _add(store, minutes=1.0, basis="bound")
    est = estimate_task(store, "code-fix", as_of="2026-12-31")
    assert est["suggested_minutes"] == 2.5
    assert est["n_rows"] == 2
    assert est["n_under_1_min"] == 2
    assert "plus 2 rows under 1 min" in est["basis_text"]


def test_only_measured_done_rows_without_unclear_wait_count(store):
    _add(store, minutes=10.0)
    _add(store, minutes=10.0)
    _add(store, minutes=100.0, basis="estimated")
    _add(store, minutes=100.0, basis="unmeasured")
    _add(store, minutes=100.0, end_state="failed")
    _add(store, minutes=100.0, end_state="cancelled")
    _add(store, minutes=100.0, end_state="crashed", ended_at=None)
    _add(store, minutes=100.0, wait_unclear=1)
    est = estimate_task(store, "code-fix", as_of="2026-12-31")
    assert est["n_rows"] == 2
    assert est["suggested_minutes"] == 10.0


def test_size_group_used_only_at_five_rows(store):
    for m in (5.0, 5.0, 5.0, 5.0, 5.0):
        _add(store, minutes=m, size_class="S")
    for m in (50.0, 50.0):
        _add(store, minutes=m, size_class="L")
    est_s = estimate_task(store, "code-fix", size_class="S", as_of="2026-12-31")
    assert est_s["group_used"] == "size"
    assert est_s["suggested_minutes"] == 5.0
    assert est_s["n_rows"] == 5
    assert est_s["size_class"] == "S"
    # Only two rows for L, so the type group is used instead.
    est_l = estimate_task(store, "code-fix", size_class="L", as_of="2026-12-31")
    assert est_l["group_used"] == "type"
    assert est_l["size_class"] is None
    assert est_l["n_rows"] == 7


def test_window_outside_rows_not_counted_and_max_rows_cap(store):
    _add(store, minutes=1.0, span_date="2025-01-01")
    _add(store, minutes=1.0, span_date="2026-08-01")
    est = estimate_task(store, "code-fix", as_of="2026-12-31")
    assert est["n_rows"] == 1
    assert est["earliest_date"] == "2026-08-01"

    for i in range(35):
        _add(store, minutes=float(i), span_date="2026-12-01")
    capped = estimate_task(store, "code-fix", as_of="2026-12-31", max_rows=30)
    assert capped["n_rows"] == 30
    assert capped["suggested_minutes"] != 18.0  # all 35 would give 17, 30 newest are 5..34


def test_unknown_type_maps_to_other_and_no_other_types_used(store):
    _add(store, task_type="review", minutes=50.0)
    est = estimate_task(store, "not-a-type", as_of="2026-12-31")
    assert est["task_type"] == "other"
    assert est["n_rows"] == 0
    assert est["suggested_minutes"] is None


def test_two_workspaces_have_separate_estimates(tmp_path):
    s1 = TimingStore.open(Database(tmp_path / "w1").db_path)
    s2 = TimingStore.open(Database(tmp_path / "w2").db_path)
    _add(s1, minutes=12.0)
    assert estimate_task(s1, "code-fix", as_of="2026-12-31")["n_rows"] == 1
    assert estimate_task(s2, "code-fix", as_of="2026-12-31")["n_rows"] == 0
    s1.close()
    s2.close()


def test_estimator_does_not_import_approvals_budget_or_judgment():
    path = Path(__file__).resolve().parents[1] / "src" / "kompany" / "core" / "task_timing.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = ("budget_gate", "approval_judgment", "approvals")
    for name in imported:
        assert not any(part in name for part in forbidden), name

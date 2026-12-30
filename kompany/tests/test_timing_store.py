"""Timing tables, migration and store (#211). Invented data only."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

import pytest

from kompany.state.database import Database
from kompany.state.database_parts.migrations_timing import run_migrations_timing
from kompany.state.timing_store import TimingStore, work_minutes

TABLES = {"timing_spans", "timing_waits", "timing_estimates"}


@dataclass(frozen=True)
class FakeRow:
    """Same fields as the importer's ImportedRow; kept local to stay independent."""

    date: str
    who_role: str
    task_type: str
    size_units: float | None
    size_unit_name: str | None
    started_at: str | None
    ended_at: str | None
    minutes: float | None
    basis: str
    date_inferred: bool
    import_key: str


def _row(key: str, **kw) -> FakeRow:
    base = dict(
        date="2000-01-01",
        who_role="orca",
        task_type="doc-draft",
        size_units=3.0,
        size_unit_name="files",
        started_at="2000-01-01T09:00:00",
        ended_at="2000-01-01T09:05:00",
        minutes=5.0,
        basis="measured",
        date_inferred=False,
        import_key=key,
    )
    base.update(kw)
    return FakeRow(**base)


def _tables(path) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def test_fresh_database_has_tables_and_task_columns(tmp_path):
    db = Database(tmp_path)
    assert TABLES <= _tables(db.db_path)
    cols = {r[1] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
    assert {"started_at", "task_type", "size_class"} <= cols


def test_migration_reruns_and_old_database_gets_tables(tmp_path):
    db = Database(tmp_path)
    run_migrations_timing(db.conn)
    run_migrations_timing(db.conn)  # idempotent, columns already there
    db.conn.execute("DROP TABLE timing_spans")
    db.conn.execute("DROP TABLE timing_waits")
    db.conn.execute("DROP TABLE timing_estimates")
    db.conn.commit()
    db.conn.close()
    assert not (TABLES & _tables(tmp_path / "kompany.db"))
    Database(tmp_path)  # startup migration adds them back
    assert TABLES <= _tables(tmp_path / "kompany.db")


def test_backup_snapshot_carries_tables_and_rows(tmp_path):
    db = Database(tmp_path / "a")
    store = TimingStore.open(db.db_path)
    store.add_imported([_row("k1")], file_sha256="0" * 64)
    dst = sqlite3.connect(tmp_path / "copy.db")
    src = sqlite3.connect(db.db_path)
    src.backup(dst)
    src.close()
    n = dst.execute("SELECT COUNT(*) FROM timing_spans").fetchone()[0]
    dst.close()
    assert n == 1


def test_add_imported_is_one_transaction_and_skips_duplicates(tmp_path):
    db = Database(tmp_path)
    store = TimingStore.open(db.db_path)
    rows = [_row("k1"), _row("k2", basis="estimated", minutes=30.0), _row("k3", basis="bound", minutes=1.0)]
    first = store.add_imported(rows, file_sha256="a" * 64)
    assert (first.added, first.skipped_duplicate, first.total) == (3, 0, 3)
    again = store.add_imported(rows, file_sha256="a" * 64)
    assert (again.added, again.skipped_duplicate) == (0, 3)
    count = store.conn.execute("SELECT COUNT(*) FROM timing_spans").fetchone()[0]
    assert count == 3
    audits = store.conn.execute(
        "SELECT detail FROM audit_log WHERE action = 'timing.import' ORDER BY id"
    ).fetchall()
    assert len(audits) == 2
    detail = json.loads(audits[0][0])
    assert set(detail) == {"file_sha256", "added", "skipped_duplicate", "total"}


def test_add_imported_rolls_back_on_failure(tmp_path):
    db = Database(tmp_path)
    store = TimingStore.open(db.db_path)

    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("bad row")

    with pytest.raises(RuntimeError):
        store.add_imported([_row("k1"), Broken()], file_sha256="b" * 64)  # type: ignore[list-item]
    assert store.conn.execute("SELECT COUNT(*) FROM timing_spans").fetchone()[0] == 0


def test_values_outside_fixed_lists_are_not_stored(tmp_path):
    db = Database(tmp_path)
    store = TimingStore.open(db.db_path)
    store.add_imported(
        [_row("k1", who_role="someone", task_type="nope", size_unit_name="meters")],
        file_sha256="c" * 64,
    )
    r = store.conn.execute(
        "SELECT who_role, task_type, size_units, size_unit_name FROM timing_spans"
    ).fetchone()
    assert tuple(r) == ("other", "other", None, None)


def test_known_import_keys_read_only_and_without_table(tmp_path):
    db = Database(tmp_path)
    store = TimingStore.open(db.db_path)
    store.add_imported([_row("k1"), _row("k2")], file_sha256="d" * 64)
    store.close()
    ro = TimingStore.open_readonly(db.db_path)
    assert ro.known_import_keys(["k1", "k9"]) == {"k1"}
    with pytest.raises(sqlite3.OperationalError):
        ro.conn.execute("DELETE FROM timing_spans")
    ro.close()

    bare = tmp_path / "bare.db"
    sqlite3.connect(bare).close()
    ro2 = TimingStore.open_readonly(bare)
    assert ro2.known_import_keys(["k1"]) == set()
    assert "timing_spans" not in _tables(bare)


def test_span_end_states_and_crash(tmp_path):
    db = Database(tmp_path)
    store = TimingStore.open(db.db_path)
    ids = {}
    for state in ("done", "failed", "cancelled"):
        sid = store.start_span("task", f"t-{state}", started_at="2000-01-01T09:00:00+00:00")
        store.end_span(sid, state, ended_at="2000-01-01T09:10:00+00:00")
        ids[state] = sid
    open_id = store.start_span("task", "t-open", started_at="2000-01-01T09:00:00+00:00")
    crashed = store.mark_crashed_before("2000-01-02T00:00:00+00:00")
    assert crashed == [open_id]
    for state, sid in ids.items():
        span = store.get_span(sid)
        assert span["end_state"] == state and span["ended_at"]
        assert span["minutes"] == pytest.approx(10.0)
    span = store.get_span(open_id)
    assert span["end_state"] == "crashed" and span["ended_at"] is None and span["minutes"] is None


def test_work_is_total_minus_union_of_waits(tmp_path):
    db = Database(tmp_path)
    store = TimingStore.open(db.db_path)
    sid = store.start_span("task", "t1", started_at="2000-01-01T09:00:00+00:00")
    store.add_wait(sid, "approval", "2000-01-01T09:10:00+00:00", "2000-01-01T09:20:00+00:00", ref_id="a1")
    store.add_wait(sid, "approval", "2000-01-01T09:10:00+00:00", "2000-01-01T09:20:00+00:00", ref_id="a1")
    store.add_wait(sid, "pause", "2000-01-01T09:15:00+00:00", "2000-01-01T09:25:00+00:00")
    store.add_wait(sid, "retry_backoff", "2000-01-01T09:40:00+00:00", "2000-01-01T09:45:00+00:00")
    store.end_span(sid, "done", ended_at="2000-01-01T10:00:00+00:00")
    assert len(store.waits_for(sid)) == 3  # same approval stored once
    assert store.get_span(sid)["minutes"] == pytest.approx(60 - 15 - 5)


def test_work_minutes_helper_edges():
    assert work_minutes(None, "2000-01-01T00:00:00", []) == (None, 0.0)
    work, wait = work_minutes(
        "2000-01-01T09:00:00", "2000-01-01T09:30:00", [("2000-01-01T08:00:00", None)]
    )
    assert (work, wait) == (0.0, 30.0)


def test_unmatched_approval_counted_apart_and_wait_unclear(tmp_path):
    db = Database(tmp_path)
    store = TimingStore.open(db.db_path)
    sid = store.start_span("task", "t1", project_id="p1", started_at="2000-01-01T09:00:00+00:00")
    store.add_wait(None, "approval", "2000-01-01T09:05:00+00:00", "2000-01-01T09:06:00+00:00",
                   ref_id="a9", project_id="p1")
    store.add_wait(None, "approval", "2000-01-01T09:05:00+00:00", "2000-01-01T09:06:00+00:00",
                   ref_id="a9", project_id="p1")
    assert store.unmatched_approval_count() == 1
    over = store.overlapping_task_spans("p1", "2000-01-01T09:05:00+00:00", "2000-01-01T09:06:00+00:00")
    store.mark_wait_unclear(s["id"] for s in over)
    assert store.get_span(sid)["wait_unclear"] == 1


def test_estimate_saved_once(tmp_path):
    db = Database(tmp_path)
    store = TimingStore.open(db.db_path)
    assert store.save_estimate("t1", {"suggested_minutes": 2.0, "n_rows": 3, "window_text": "w", "basis_text": "b"})
    assert not store.save_estimate("t1", {"suggested_minutes": 9.0, "n_rows": 9, "window_text": "w", "basis_text": "b"})
    est = store.get_estimate("t1")
    assert est["suggested_minutes"] == 2.0 and est["n_rows"] == 3

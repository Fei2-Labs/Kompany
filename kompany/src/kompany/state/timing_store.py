"""Task timing store (#211) on a plain ``sqlite3`` connection.

Deliberately not built on :class:`kompany.state.database.Database`: that class
runs migrations when it opens, which is a write. The import preview needs a
read-only connection, and the engine recorder uses its own short-timeout
connection so a slow timing write can never hold the engine up.

Rows hold ids, times, fixed-list values and numbers only. No free text from a
timing table is ever stored (no notes, no size text, no raw ``who``).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Sequence

from kompany.state.database_parts.migrations_timing import (
    BASES,
    END_STATES,
    SIZE_CLASSES,
    SIZE_UNIT_NAMES,
    SUBJECT_KINDS,
    TASK_TYPES,
    WAIT_KINDS,
    WHO_ROLES,
    run_migrations_timing,
)

if TYPE_CHECKING:  # typing only; the import module belongs to the importer
    from kompany.core.timing_import import ImportedRow

__all__ = ["ImportResult", "TimingStore", "utc_now", "parse_ts", "work_minutes"]

_KEY_CHUNK = 500


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def parse_ts(value: str | None) -> datetime | None:
    """Parse an ISO time; naive values count as UTC. Bad input gives None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def work_minutes(
    started_at: str | None,
    ended_at: str | None,
    waits: Iterable[tuple[str | None, str | None]],
) -> tuple[float | None, float]:
    """Return (work minutes, wait minutes) for one span.

    Work = total - union of waits clipped to the span. A wait without an end
    runs to the span end. Overlapping waits are counted once.
    """
    start, end = parse_ts(started_at), parse_ts(ended_at)
    if start is None or end is None or end < start:
        return None, 0.0
    clipped: list[tuple[datetime, datetime]] = []
    for w_start, w_end in waits:
        ws = parse_ts(w_start)
        if ws is None:
            continue
        we = parse_ts(w_end) or end
        ws, we = max(ws, start), min(we, end)
        if we > ws:
            clipped.append((ws, we))
    clipped.sort()
    wait_s = 0.0
    cur_s: datetime | None = None
    cur_e: datetime | None = None
    for ws, we in clipped:
        if cur_e is None or ws > cur_e:
            if cur_s is not None and cur_e is not None:
                wait_s += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = ws, we
        elif we > cur_e:
            cur_e = we
    if cur_s is not None and cur_e is not None:
        wait_s += (cur_e - cur_s).total_seconds()
    total_s = (end - start).total_seconds()
    return round((total_s - wait_s) / 60.0, 4), round(wait_s / 60.0, 4)


@dataclass(frozen=True)
class ImportResult:
    added: int
    skipped_duplicate: int
    total: int


def _one_of(value: Any, allowed: tuple[str, ...], default: str | None) -> str | None:
    return value if value in allowed else default


class TimingStore:
    """Read and write the timing tables on one ``sqlite3`` connection."""

    def __init__(self, conn: sqlite3.Connection, *, lock: threading.RLock | None = None):
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self._lock = lock or threading.RLock()

    # -- opening -----------------------------------------------------------

    @classmethod
    def open(cls, db_path: str | Path, *, busy_timeout_ms: int = 250) -> "TimingStore":
        """Writable connection with a short busy timeout; creates the tables."""
        conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=busy_timeout_ms / 1000)
        try:
            conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            store = cls(conn)
            with store._lock:
                run_migrations_timing(conn)
                conn.commit()
            return store
        except BaseException:
            conn.close()
            raise

    @classmethod
    def open_readonly(cls, db_path: str | Path) -> "TimingStore":
        """Read-only connection (``mode=ro``); never creates or migrates."""
        uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        return cls(conn)

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self.conn
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def _rows(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, tuple(params)).fetchall()

    def _has_table(self, name: str) -> bool:
        try:
            row = self._rows(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            )
        except sqlite3.Error:
            return False
        return bool(row)

    # -- import ------------------------------------------------------------

    def known_import_keys(self, keys: Iterable[str]) -> set[str]:
        """Keys already stored. Works read-only; empty set without the table."""
        wanted = [k for k in dict.fromkeys(keys) if k]
        if not wanted or not self._has_table("timing_spans"):
            return set()
        found: set[str] = set()
        for i in range(0, len(wanted), _KEY_CHUNK):
            chunk = wanted[i : i + _KEY_CHUNK]
            marks = ",".join("?" for _ in chunk)
            rows = self._rows(
                f"SELECT import_key FROM timing_spans WHERE import_key IN ({marks})", chunk
            )
            found.update(r["import_key"] for r in rows)
        return found

    def add_imported(self, rows: list["ImportedRow"], *, file_sha256: str) -> ImportResult:
        """Insert parsed rows in one transaction; duplicates are skipped.

        The audit entry holds only the file sha256 and the counts.
        """
        added = 0
        with self._tx() as conn:
            for row in rows:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO timing_spans
                       (subject_kind, task_type, size_units, size_unit_name, who_role,
                        span_date, date_inferred, started_at, ended_at, minutes,
                        end_state, origin, basis, import_key)
                       VALUES ('external', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'done', 'import', ?, ?)""",
                    (
                        _one_of(row.task_type, TASK_TYPES, "other"),
                        row.size_units if row.size_unit_name in SIZE_UNIT_NAMES else None,
                        _one_of(row.size_unit_name, SIZE_UNIT_NAMES, None),
                        _one_of(row.who_role, WHO_ROLES, "other"),
                        row.date,
                        1 if row.date_inferred else 0,
                        row.started_at,
                        row.ended_at,
                        row.minutes,
                        _one_of(row.basis, BASES, "unmeasured"),
                        row.import_key,
                    ),
                )
                added += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            result = ImportResult(added=added, skipped_duplicate=len(rows) - added, total=len(rows))
            conn.execute(
                "INSERT INTO audit_log (event_type, action, detail) VALUES (?, ?, ?)",
                (
                    "timing",
                    "timing.import",
                    json.dumps(
                        {
                            "file_sha256": file_sha256,
                            "added": result.added,
                            "skipped_duplicate": result.skipped_duplicate,
                            "total": result.total,
                        }
                    ),
                ),
            )
        return result

    # -- engine spans ------------------------------------------------------

    def start_span(
        self,
        subject_kind: str,
        subject_id: str | None,
        *,
        project_id: str | None = None,
        parent_id: int | None = None,
        task_type: str | None = None,
        size_class: str | None = None,
        run_id: str | None = None,
        started_at: str | None = None,
    ) -> int:
        if subject_kind not in SUBJECT_KINDS:
            raise ValueError(f"unknown subject_kind: {subject_kind}")
        ts = started_at or utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                """INSERT INTO timing_spans
                   (subject_kind, subject_id, parent_id, project_id, task_type, size_class,
                    span_date, started_at, end_state, origin, basis, run_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', 'engine', 'measured', ?)""",
                (
                    subject_kind,
                    subject_id,
                    parent_id,
                    project_id,
                    _one_of(task_type, TASK_TYPES, "other"),
                    _one_of(size_class, SIZE_CLASSES, None),
                    ts[:10],
                    ts,
                    run_id,
                ),
            )
            return int(cur.lastrowid)

    def open_span(self, subject_kind: str, subject_id: str) -> dict[str, Any] | None:
        rows = self._rows(
            """SELECT * FROM timing_spans
               WHERE subject_kind = ? AND subject_id = ? AND end_state = 'open'
               ORDER BY id DESC LIMIT 1""",
            (subject_kind, subject_id),
        )
        return dict(rows[0]) if rows else None

    def first_span(self, subject_kind: str, subject_id: str) -> dict[str, Any] | None:
        rows = self._rows(
            """SELECT * FROM timing_spans WHERE subject_kind = ? AND subject_id = ?
               ORDER BY id ASC LIMIT 1""",
            (subject_kind, subject_id),
        )
        return dict(rows[0]) if rows else None

    def last_closed_span(self, subject_kind: str, subject_id: str) -> dict[str, Any] | None:
        rows = self._rows(
            """SELECT * FROM timing_spans WHERE subject_kind = ? AND subject_id = ?
               AND end_state != 'open' ORDER BY id DESC LIMIT 1""",
            (subject_kind, subject_id),
        )
        return dict(rows[0]) if rows else None

    def get_span(self, span_id: int) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM timing_spans WHERE id = ?", (span_id,))
        return dict(rows[0]) if rows else None

    def spans_for(self, subject_kind: str, subject_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._rows(
                "SELECT * FROM timing_spans WHERE subject_kind = ? AND subject_id = ? ORDER BY id",
                (subject_kind, subject_id),
            )
        ]

    def end_span(self, span_id: int, end_state: str, *, ended_at: str | None = None) -> None:
        """Close an open span and store its work minutes (total - waits)."""
        if end_state not in END_STATES or end_state == "open":
            raise ValueError(f"bad end_state: {end_state}")
        ts = None if end_state == "crashed" else (ended_at or utc_now())
        with self._tx() as conn:
            conn.execute(
                "UPDATE timing_spans SET end_state = ?, ended_at = ? "
                "WHERE id = ? AND end_state = 'open'",
                (end_state, ts, span_id),
            )
        self.refresh_minutes(span_id)

    def refresh_minutes(self, span_id: int) -> float | None:
        span = self.get_span(span_id)
        if span is None or span["origin"] != "engine":
            return None
        waits = [(w["started_at"], w["ended_at"]) for w in self.waits_for(span_id)]
        work, _ = work_minutes(span["started_at"], span["ended_at"], waits)
        with self._tx() as conn:
            conn.execute("UPDATE timing_spans SET minutes = ? WHERE id = ?", (work, span_id))
        return work

    def mark_wait_unclear(self, span_ids: Iterable[int]) -> int:
        ids = [int(i) for i in span_ids]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        with self._tx() as conn:
            cur = conn.execute(
                f"UPDATE timing_spans SET wait_unclear = 1 WHERE id IN ({marks})", ids
            )
            return int(cur.rowcount or 0)

    def mark_crashed_before(self, process_started_at: str) -> list[int]:
        """Mark open engine spans started before this process as crashed."""
        cutoff = parse_ts(process_started_at)
        if cutoff is None:
            return []
        rows = self._rows(
            "SELECT id, started_at FROM timing_spans WHERE end_state = 'open' AND origin = 'engine'"
        )
        ids = [r["id"] for r in rows if (parse_ts(r["started_at"]) or cutoff) < cutoff]
        if ids:
            marks = ",".join("?" for _ in ids)
            with self._tx() as conn:
                conn.execute(
                    f"UPDATE timing_spans SET end_state = 'crashed', ended_at = NULL "
                    f"WHERE id IN ({marks})",
                    ids,
                )
        return ids

    def overlapping_task_spans(
        self, project_id: str, started_at: str, ended_at: str | None
    ) -> list[dict[str, Any]]:
        """Task spans of one project whose interval overlaps the given one."""
        start = parse_ts(started_at)
        end = parse_ts(ended_at) or datetime.now(UTC)
        if start is None:
            return []
        out = []
        for r in self._rows(
            "SELECT * FROM timing_spans WHERE project_id = ? AND subject_kind = 'task' "
            "AND origin = 'engine'",
            (project_id,),
        ):
            s = parse_ts(r["started_at"])
            e = parse_ts(r["ended_at"]) or datetime.now(UTC)
            if s is not None and s < end and e > start:
                out.append(dict(r))
        return out

    # -- waits -------------------------------------------------------------

    def add_wait(
        self,
        span_id: int | None,
        wait_kind: str,
        started_at: str,
        ended_at: str | None = None,
        *,
        ref_id: str | None = None,
        project_id: str | None = None,
    ) -> bool:
        """Store one wait. With ``ref_id`` the same wait is stored once."""
        if wait_kind not in WAIT_KINDS:
            raise ValueError(f"unknown wait_kind: {wait_kind}")
        with self._tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO timing_waits
                   (span_id, project_id, wait_kind, ref_id, started_at, ended_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (span_id, project_id, wait_kind, ref_id, started_at, ended_at),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    def upsert_wait(
        self,
        span_id: int | None,
        wait_kind: str,
        started_at: str,
        ended_at: str | None = None,
        *,
        ref_id: str | None = None,
        project_id: str | None = None,
    ) -> bool:
        """Insert one wait or update its end, keyed by ``(kind, ref_id, span)``.

        Existing waits are found by the same key as the unique index, so
        syncing the same approval or pause twice never adds a second row.
        """
        if wait_kind not in WAIT_KINDS:
            raise ValueError(f"unknown wait_kind: {wait_kind}")
        with self._tx() as conn:
            if ref_id is not None:
                row = conn.execute(
                    """SELECT id, started_at, ended_at FROM timing_waits
                       WHERE wait_kind = ? AND ref_id = ? AND COALESCE(span_id, 0) = COALESCE(?, 0)""",
                    (wait_kind, ref_id, span_id),
                ).fetchone()
                if row is not None:
                    if ended_at is not None and row["ended_at"] is None:
                        conn.execute(
                            "UPDATE timing_waits SET ended_at = ?, started_at = COALESCE(started_at, ?) WHERE id = ?",
                            (ended_at, started_at, row["id"]),
                        )
                        return True
                    return False
            cur = conn.execute(
                """INSERT OR IGNORE INTO timing_waits
                   (span_id, project_id, wait_kind, ref_id, started_at, ended_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (span_id, project_id, wait_kind, ref_id, started_at, ended_at),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    def update_task_columns(
        self,
        task_id: str,
        *,
        started_at: str | None = None,
        task_type: str | None = None,
        size_class: str | None = None,
    ) -> None:
        """Fill the optional timing columns on ``tasks``; existing values stay."""
        try:
            with self._tx() as conn:
                if started_at is not None:
                    conn.execute(
                        "UPDATE tasks SET started_at = COALESCE(started_at, ?) WHERE id = ?",
                        (started_at, task_id),
                    )
                if task_type in TASK_TYPES:
                    conn.execute(
                        "UPDATE tasks SET task_type = COALESCE(task_type, ?) WHERE id = ?",
                        (task_type, task_id),
                    )
                if size_class in SIZE_CLASSES:
                    conn.execute(
                        "UPDATE tasks SET size_class = COALESCE(size_class, ?) WHERE id = ?",
                        (size_class, task_id),
                    )
        except sqlite3.Error:
            pass  # a pre-migration or crashed-owner DB still records the span

    def close_open_waits(self, span_id: int, wait_kind: str, ended_at: str | None = None) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE timing_waits SET ended_at = ? "
                "WHERE span_id = ? AND wait_kind = ? AND ended_at IS NULL",
                (ended_at or utc_now(), span_id, wait_kind),
            )
            return int(cur.rowcount or 0)

    def waits_for(self, span_id: int) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._rows(
                "SELECT * FROM timing_waits WHERE span_id = ? ORDER BY started_at", (span_id,)
            )
        ]

    def unmatched_approval_count(self) -> int:
        if not self._has_table("timing_waits"):
            return 0
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM timing_waits WHERE span_id IS NULL AND wait_kind = 'approval'"
        )
        return int(rows[0]["n"] or 0)

    # -- estimate inputs ---------------------------------------------------

    def done_rows(
        self, task_type: str, size_class: str | None, *, since_date: str
    ) -> list[dict[str, Any]]:
        """Finished rows of one type (and size), newest first, from ``since_date``.

        Returns every basis; the estimator picks what it may use.
        """
        sql = (
            "SELECT id, basis, minutes, span_date, started_at, wait_unclear, end_state "
            "FROM timing_spans WHERE task_type = ? AND subject_kind IN ('task', 'external') "
            "AND end_state = 'done' AND COALESCE(span_date, '') >= ?"
        )
        params: list[Any] = [task_type, since_date]
        if size_class is not None:
            sql += " AND size_class = ?"
            params.append(size_class)
        sql += " ORDER BY COALESCE(span_date, '') DESC, COALESCE(started_at, '') DESC, id DESC"
        if not self._has_table("timing_spans"):
            return []
        return [dict(r) for r in self._rows(sql, params)]

    def state_counts(self) -> dict[str, int]:
        """Rows per end_state and per basis, for the panel's side counts."""
        if not self._has_table("timing_spans"):
            return {}
        out: dict[str, int] = {}
        for r in self._rows(
            "SELECT end_state AS k, COUNT(*) AS n FROM timing_spans GROUP BY end_state"
        ):
            out[f"end_state:{r['k']}"] = int(r["n"])
        for r in self._rows("SELECT basis AS k, COUNT(*) AS n FROM timing_spans GROUP BY basis"):
            out[f"basis:{r['k']}"] = int(r["n"])
        rows = self._rows("SELECT COUNT(*) AS n FROM timing_spans WHERE wait_unclear = 1")
        out["wait_unclear"] = int(rows[0]["n"] or 0)
        return out

    def save_estimate(self, task_id: str, estimate: dict[str, Any]) -> bool:
        """Store the estimate once; a second call for the same task is ignored."""
        with self._tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO timing_estimates
                   (task_id, task_type, size_class, suggested_minutes, n_rows,
                    n_under_1_min, earliest_date, group_used, window_text, basis_text, made_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    estimate.get("task_type", "other"),
                    estimate.get("size_class"),
                    estimate.get("suggested_minutes"),
                    int(estimate.get("n_rows") or 0),
                    int(estimate.get("n_under_1_min") or 0),
                    estimate.get("earliest_date"),
                    estimate.get("group_used", "type"),
                    estimate.get("window_text", ""),
                    estimate.get("basis_text", ""),
                    estimate.get("made_at") or utc_now(),
                ),
            )
            return bool(cur.rowcount and cur.rowcount > 0)

    def get_estimate(self, task_id: str) -> dict[str, Any] | None:
        if not self._has_table("timing_estimates"):
            return None
        rows = self._rows("SELECT * FROM timing_estimates WHERE task_id = ?", (task_id,))
        return dict(rows[0]) if rows else None

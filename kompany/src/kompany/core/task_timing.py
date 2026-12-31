"""Measured task estimates (#211).

The estimate for a new task is the median of finished measured rows of the
same task type. It is advice only: nothing here changes approvals, budgets,
the ledger or scheduling.
"""

from __future__ import annotations

import statistics
from datetime import UTC, date, datetime, timedelta
from typing import Any

from kompany.state.database_parts.migrations_timing import (
    SIZE_CLASSES,
    TASK_TYPES,
)
from kompany.state.timing_store import TimingStore

WINDOW_DAYS = 180
MAX_ROWS = 30
MIN_SIZE_GROUP_ROWS = 5
LOW_DATA_ROWS = 5
NO_MEASUREMENT_TEXT = "no measurement yet"


def _as_date(value: str | date | datetime | None) -> date:
    if value is None:
        return datetime.now(UTC).date()
    if isinstance(value, datetime):
        return value.astimezone(UTC).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _clean_type(task_type: str | None) -> str:
    return task_type if task_type in TASK_TYPES else "other"


def _clean_size(size_class: str | None) -> str | None:
    return size_class if size_class in SIZE_CLASSES else None


def _usable(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Finished measured rows without an unclear wait, newest first, capped."""
    out: list[dict[str, Any]] = []
    for row in rows:
        if row.get("basis") != "measured" or row.get("wait_unclear"):
            continue
        if row.get("minutes") is None:
            continue
        out.append(row)
        if len(out) >= MAX_ROWS:
            break
    return out


def _under_one_min(rows: list[dict[str, Any]]) -> int:
    return sum(
        1
        for row in rows
        if row.get("basis") == "bound"
        and not row.get("wait_unclear")
        and row.get("minutes") is not None
        and float(row["minutes"]) <= 1.0
    )


def _median_text(median: float, n: int, under: int) -> str:
    parts = [f"median {median:.1f} min", f"n={n}"]
    if n < LOW_DATA_ROWS:
        parts.append("low data")
    if under:
        word = "row" if under == 1 else "rows"
        parts.append(f"plus {under} {word} under 1 min")
    return ", ".join(parts)


def _result(
    task_type: str,
    size_class: str | None,
    *,
    group_used: str,
    window_text: str,
    measured: list[dict[str, Any]],
    under: int,
) -> dict[str, Any]:
    n = len(measured)
    if not n:
        return {
            "task_type": task_type,
            "size_class": size_class,
            "suggested_minutes": None,
            "n_rows": 0,
            "n_under_1_min": under,
            "earliest_date": None,
            "group_used": group_used,
            "window_text": window_text,
            "basis_text": NO_MEASUREMENT_TEXT,
            "low_data": True,
            "no_data": True,
        }
    median = float(statistics.median([float(row["minutes"]) for row in measured]))
    dates = [str(row["span_date"]) for row in measured if row.get("span_date")]
    earliest = min(dates) if dates else None
    return {
        "task_type": task_type,
        "size_class": size_class if group_used == "size" else None,
        "suggested_minutes": round(median, 4),
        "n_rows": n,
        "n_under_1_min": under,
        "earliest_date": earliest,
        "group_used": group_used,
        "window_text": window_text,
        "basis_text": _median_text(median, n, under),
        "low_data": n < LOW_DATA_ROWS,
        "no_data": False,
    }


def estimate_task(
    store: TimingStore,
    task_type: str | None,
    size_class: str | None = None,
    *,
    as_of: str | date | datetime | None = None,
    window_days: int = WINDOW_DAYS,
    max_rows: int = MAX_ROWS,
) -> dict[str, Any]:
    """Estimate minutes for one task type (and size when enough rows exist).

    Rows are the last ``window_days`` days, newest ``max_rows``, with
    ``basis='measured'``, ``end_state='done'`` and ``wait_unclear=0``.
    A type+size group is used only when it has at least 5 usable rows;
    otherwise the type-only group is used. With 0 usable rows there is no
    number and the text is ``no measurement yet``.
    """
    task_type = _clean_type(task_type)
    size_class = _clean_size(size_class)
    day = _as_date(as_of)
    cutoff = (day - timedelta(days=window_days)).isoformat()
    window_text = f"last {window_days} days, up to {max_rows} rows"

    # A smaller max_rows is allowed for tests and callers; apply it.
    def _cap(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return _usable(rows)[:max_rows]

    type_raw = store.done_rows(task_type, None, since_date=cutoff)
    type_measured = _cap(type_raw)

    if size_class is not None:
        size_raw = store.done_rows(task_type, size_class, since_date=cutoff)
        size_measured = _cap(size_raw)
        if len(size_measured) >= MIN_SIZE_GROUP_ROWS:
            return _result(
                task_type,
                size_class,
                group_used="size",
                window_text=window_text,
                measured=size_measured,
                under=_under_one_min(size_raw),
            )

    return _result(
        task_type,
        None,
        group_used="type",
        window_text=window_text,
        measured=type_measured,
        under=_under_one_min(type_raw),
    )


def estimate_for_task(
    store: TimingStore,
    task_type: str | None,
    size_class: str | None = None,
    *,
    as_of: str | date | datetime | None = None,
) -> dict[str, Any]:
    """Alias used by the API and recorder."""
    return estimate_task(store, task_type, size_class, as_of=as_of)


# --------------------------------------------------------------------------
# Engine recording points. Every public helper is best-effort: a timing
# failure is logged and the engine keeps working.
# --------------------------------------------------------------------------

from contextlib import contextmanager  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import uuid  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Iterator  # noqa: E402

from kompany.state.timing_store import parse_ts, utc_now  # noqa: E402

_log = logging.getLogger(__name__)

_TASK_END_STATE = {
    "completed": "done",
    "delivered": "done",
    "blocked": "done",
    "failed": "failed",
    "cancelled": "cancelled",
}


def _process_started_at() -> str:
    try:
        from kompany.core import build_info

        value = getattr(build_info, "_STARTED_AT", None)
        if isinstance(value, str) and value:
            return value
    except Exception:  # noqa: BLE001
        pass
    return utc_now()


class TimingRecorder:
    """Writes timing rows on its own short-timeout SQLite connection."""

    def __init__(self, db_path: str | Path, *, process_started_at: str | None = None):
        self.db_path = Path(db_path)
        self.process_started_at = process_started_at or _process_started_at()
        self._started = False

    def _safe(self, label: str, fn, *args, **kwargs):
        # Open and close per call: restore refuses while this process holds
        # any descriptor on kompany.db, -wal or -shm (0.1.41 dashboard restore).
        store: TimingStore | None = None
        try:
            store = TimingStore.open(self.db_path)
            return fn(store, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — recording must never break work
            _log.warning("timing %s failed: %s", label, exc)
            return None
        finally:
            if store is not None:
                try:
                    store.close()
                except Exception:  # noqa: BLE001
                    pass

    # -- startup / sync ----------------------------------------------------

    def startup(self) -> None:
        if self._started:
            return
        self._started = True
        self._safe("startup", self._startup)

    def _startup(self, store: TimingStore) -> None:
        store.mark_crashed_before(self.process_started_at)
        self._sync_open_task_spans(store)
        self._sync_approval_waits(store)
        self._sync_pause_waits(store)
        self._record_restart_wait(store)

    def sync(self) -> None:
        self._safe("sync", self._sync)

    def _sync(self, store: TimingStore) -> None:
        self._sync_open_task_spans(store)
        self._sync_approval_waits(store)
        self._sync_pause_waits(store)

    def _sync_open_task_spans(self, store: TimingStore) -> None:
        for span in store.conn.execute(
            "SELECT * FROM timing_spans WHERE end_state = 'open' AND origin = 'engine'"
        ).fetchall():
            kind = span["subject_kind"]
            if kind == "task":
                try:
                    row = store.conn.execute(
                        "SELECT status FROM tasks WHERE id = ?", (span["subject_id"],)
                    ).fetchone()
                except Exception:  # noqa: BLE001
                    row = None
                if row is None:
                    continue
                end_state = _TASK_END_STATE.get(str(row["status"]))
                if end_state:
                    store.end_span(int(span["id"]), end_state)
            elif kind == "agent_run":
                # An open agent run can only belong to a task that is still
                # active; if the task closed without us seeing it, close the run.
                parent = (
                    store.get_span(int(span["parent_id"])) if span["parent_id"] else None
                )
                if parent is not None and parent["end_state"] != "open":
                    store.end_span(int(span["id"]), "done")

    def _sync_approval_waits(self, store: TimingStore) -> None:
        try:
            rows = store.conn.execute(
                """SELECT id, status, payload, project_id, created_at, resolved_at
                   FROM approval_requests ORDER BY created_at, id"""
            ).fetchall()
        except Exception:  # noqa: BLE001
            return
        for row in rows:
            approval_id = str(row["id"])
            created = row["created_at"]
            if not created:
                continue
            status = str(row["status"] or "")
            resolved = row["resolved_at"]
            ended = resolved if resolved and status not in ("pending", "snoozed") else None
            task_id = _approval_task_id(row["payload"])
            span = None
            if task_id:
                span = store.open_span("task", task_id) or store.last_closed_span(
                    "task", task_id
                )
            if span is not None:
                span_id = int(span["id"])
                store.upsert_wait(
                    span_id,
                    "approval",
                    created,
                    ended,
                    ref_id=approval_id,
                    project_id=row["project_id"] or span.get("project_id"),
                )
                if span["end_state"] != "open":
                    store.refresh_minutes(span_id)
                continue
            project_id = row["project_id"]
            store.upsert_wait(
                None,
                "approval",
                created,
                ended,
                ref_id=approval_id,
                project_id=project_id,
            )
            if project_id:
                over = store.overlapping_task_spans(
                    project_id, created, resolved or utc_now()
                )
                store.mark_wait_unclear(int(s["id"]) for s in over)

    def _sync_pause_waits(self, store: TimingStore) -> None:
        try:
            rows = store.conn.execute(
                """SELECT id, timestamp, event_type FROM audit_log
                   WHERE event_type IN ('runtime.suspended', 'runtime.resumed')
                   ORDER BY id"""
            ).fetchall()
        except Exception:  # noqa: BLE001
            return
        suspended: tuple[int, str] | None = None
        for row in rows:
            if row["event_type"] == "runtime.suspended":
                suspended = (int(row["id"]), row["timestamp"])
            elif row["event_type"] == "runtime.resumed" and suspended is not None:
                store.upsert_wait(
                    None,
                    "pause",
                    suspended[1],
                    row["timestamp"],
                    ref_id=f"audit:{suspended[0]}",
                )
                suspended = None
        if suspended is not None:
            store.upsert_wait(
                None, "pause", suspended[1], None, ref_id=f"audit:{suspended[0]}"
            )

    def _record_restart_wait(self, store: TimingStore) -> None:
        rows = store.conn.execute(
            """SELECT MAX(COALESCE(ended_at, started_at)) AS last_at
               FROM timing_spans WHERE origin = 'engine'"""
        ).fetchall()
        if not rows:
            return
        last_at = rows[0]["last_at"]
        if not last_at:
            return
        start = parse_ts(self.process_started_at)
        last = parse_ts(last_at)
        if start is None or last is None or last >= start:
            return
        store.upsert_wait(
            None,
            "restart",
            last_at,
            self.process_started_at,
            ref_id=f"restart:{self.process_started_at}",
        )

    # -- task spans --------------------------------------------------------

    def task_started(
        self,
        task_id: str,
        project_id: str | None = None,
        *,
        task_type: str | None = None,
        size_class: str | None = None,
        run_id: str | None = None,
    ) -> int | None:
        return self._safe(
            "task_started",
            self._task_started,
            task_id,
            project_id,
            task_type=task_type,
            size_class=size_class,
            run_id=run_id,
        )

    def _task_started(
        self,
        store: TimingStore,
        task_id: str,
        project_id: str | None,
        *,
        task_type: str | None,
        size_class: str | None,
        run_id: str | None,
    ) -> int | None:
        existing = store.open_span("task", task_id)
        if existing is not None:
            return int(existing["id"])
        stored_type, stored_size = _task_columns(store, task_id)
        task_type = task_type if task_type in TASK_TYPES else (stored_type or "other")
        size_class = size_class if size_class in SIZE_CLASSES else stored_size
        first = store.first_span("task", task_id)
        previous = store.last_closed_span("task", task_id)
        now = utc_now()
        started_at = now
        backoff_start: str | None = None
        if previous is not None and previous.get("ended_at"):
            prev_end = previous["ended_at"]
            if (
                parse_ts(prev_end) is not None
                and parse_ts(prev_end) < parse_ts(now)
            ):
                backoff_start = prev_end
                started_at = prev_end
        if first is None:
            est = estimate_task(store, task_type, size_class)
            store.save_estimate(task_id, est)
        span_id = store.start_span(
            "task",
            task_id,
            project_id=project_id,
            parent_id=int(first["id"]) if first is not None else None,
            task_type=task_type,
            size_class=size_class,
            run_id=run_id,
            started_at=started_at,
        )
        if backoff_start:
            store.add_wait(
                span_id,
                "retry_backoff",
                backoff_start,
                now,
                ref_id=f"retry:{span_id}",
                project_id=project_id,
            )
        store.update_task_columns(
            task_id,
            started_at=now,
            task_type=task_type,
            size_class=size_class,
        )
        return span_id

    def task_finished(
        self, task_id: str, end_state: str | None = None
    ) -> None:
        self._safe("task_finished", self._task_finished, task_id, end_state)

    def _task_finished(
        self, store: TimingStore, task_id: str, end_state: str | None
    ) -> None:
        span = store.open_span("task", task_id)
        if span is None:
            return
        state = end_state
        if state is None:
            try:
                row = store.conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
            except Exception:  # noqa: BLE001
                row = None
            state = _TASK_END_STATE.get(str(row["status"])) if row else None
        if state is None or state == "open":
            return
        self._sync_approval_waits(store)
        for run in store.conn.execute(
            """SELECT id FROM timing_spans
               WHERE subject_kind = 'agent_run' AND parent_id = ? AND end_state = 'open'""",
            (int(span["id"]),),
        ).fetchall():
            store.end_span(int(run["id"]), "done" if state == "done" else "failed")
        store.end_span(int(span["id"]), state)

    # -- agent run spans ---------------------------------------------------

    def agent_run_started(
        self,
        task_id: str | None = None,
        *,
        subject_id: str | None = None,
        run_id: str | None = None,
        project_id: str | None = None,
    ) -> int | None:
        return self._safe(
            "agent_run_started",
            self._agent_run_started,
            task_id,
            subject_id=subject_id,
            run_id=run_id,
            project_id=project_id,
        )

    def _agent_run_started(
        self,
        store: TimingStore,
        task_id: str | None,
        *,
        subject_id: str | None,
        run_id: str | None,
        project_id: str | None,
    ) -> int | None:
        parent = None
        if task_id:
            parent = store.open_span("task", task_id) or store.last_closed_span(
                "task", task_id
            )
        cancel = None
        if parent is not None:
            cancel = (int(parent["id"]), parent.get("project_id"), parent)
        run_id = run_id or _current_run_id()
        subject = subject_id or run_id or f"run-{uuid.uuid4().hex[:12]}"
        return store.start_span(
            "agent_run",
            subject,
            project_id=project_id or (cancel[1] if cancel else None),
            parent_id=cancel[0] if cancel else None,
            task_type=(cancel[2].get("task_type") if cancel else None) or "other",
            size_class=(cancel[2].get("size_class") if cancel else None),
            run_id=run_id,
        )

    def agent_run_finished(
        self, span_id: int | None, *, end_state: str = "done"
    ) -> None:
        if span_id is None:
            return
        self._safe("agent_run_finished", self._agent_run_finished, span_id, end_state)

    def _agent_run_finished(
        self, store: TimingStore, span_id: int, end_state: str
    ) -> None:
        span = store.get_span(span_id)
        if span is not None and span["end_state"] == "open":
            store.end_span(span_id, end_state)


def _approval_task_id(payload: Any) -> str | None:
    if not payload:
        return None
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("task_id")
    return value if isinstance(value, str) and value else None


def _task_columns(store: TimingStore, task_id: str) -> tuple[str | None, str | None]:
    try:
        row = store.conn.execute(
            "SELECT task_type, size_class FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None, None
    if row is None:
        return None, None
    return row["task_type"], row["size_class"]


def _current_run_id() -> str | None:
    try:
        from kompany.core.run_context import current_run_id

        return current_run_id()
    except Exception:  # noqa: BLE001
        return None


def recorder_for(engine: Any) -> TimingRecorder | None:
    try:
        db = getattr(engine, "db", None)
        db_path = getattr(db, "db_path", None)
        if db_path is None:
            return None
        rec = getattr(engine, "_timing_recorder", None)
        if rec is None:
            rec = TimingRecorder(db_path)
            try:
                setattr(engine, "_timing_recorder", rec)
            except Exception:  # noqa: BLE001
                pass
        return rec
    except Exception as exc:  # noqa: BLE001
        _log.warning("timing recorder unavailable: %s", exc)
        return None


def timing_engine_started(engine: Any) -> None:
    rec = recorder_for(engine)
    if rec is not None:
        rec.startup()


def timing_sync(engine: Any) -> None:
    rec = recorder_for(engine)
    if rec is not None:
        rec.startup()
        rec.sync()


def timing_task_started(
    engine: Any,
    task_id: str,
    project_id: str | None = None,
    *,
    task_type: str | None = None,
    size_class: str | None = None,
) -> int | None:
    rec = recorder_for(engine)
    if rec is None:
        return None
    rec.startup()
    return rec.task_started(
        task_id, project_id, task_type=task_type, size_class=size_class
    )


def timing_task_finished(engine: Any, task_id: str, end_state: str | None = None) -> None:
    rec = recorder_for(engine)
    if rec is not None:
        rec.task_finished(task_id, end_state)


@contextmanager
def timing_agent_run(
    engine: Any,
    task_id: str | None = None,
    *,
    project_id: str | None = None,
    run_id: str | None = None,
) -> Iterator[int | None]:
    """Record one agent run span; recording failures never affect the run."""
    rec = recorder_for(engine)
    span_id = None
    if rec is not None:
        rec.startup()
        span_id = rec.agent_run_started(
            task_id, project_id=project_id, run_id=run_id
        )
    failed = False
    try:
        yield span_id
    except BaseException:
        failed = True
        raise
    finally:
        if rec is not None:
            rec.agent_run_finished(span_id, end_state="failed" if failed else "done")

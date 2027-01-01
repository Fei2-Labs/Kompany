"""Read-only task timing routes (#211).

Same dashboard login as ``/observability``. Responses carry aggregates and
parsed numbers only; no per-row ``who`` ever leaves this route.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request

from kompany.core.task_timing import estimate_task
from kompany.interfaces.api_parts.dashboard import _dashboard_auth_error
from kompany.interfaces.api_parts.deps import get_engine
from kompany.state.database_parts.migrations_timing import SIZE_CLASSES, TASK_TYPES
from kompany.state.timing_store import TimingStore, work_minutes

router = APIRouter()


def _auth(engine: Any, authorization: str | None, token: str, request: Request) -> None:
    error = _dashboard_auth_error(engine.settings, authorization, token, request)
    if error is not None:
        raise error


def _read_store(engine: Any) -> TimingStore:
    return TimingStore.open_readonly(engine.db.db_path)


def _stored_estimate(store: TimingStore, task_id: str) -> dict[str, Any] | None:
    row = store.get_estimate(task_id)
    if row is None:
        return None
    n = int(row.get("n_rows") or 0)
    return {
        "task_type": row.get("task_type") or "other",
        "size_class": row.get("size_class"),
        "suggested_minutes": row.get("suggested_minutes"),
        "n_rows": n,
        "n_under_1_min": int(row.get("n_under_1_min") or 0),
        "earliest_date": row.get("earliest_date"),
        "group_used": row.get("group_used") or "type",
        "window_text": row.get("window_text") or "",
        "basis_text": row.get("basis_text") or "",
        "low_data": n < 5,
        "no_data": n == 0,
    }


def _task_row(engine: Any, task_id: str) -> dict[str, Any] | None:
    try:
        rows = engine.db.execute(
            """SELECT id, project_id, title, status, started_at, completed_at,
                      task_type, size_class, retry_count
               FROM tasks WHERE id = ?""",
            (task_id,),
        ).fetchall()
    except Exception:  # noqa: BLE001 — pre-migration or minimal fake
        rows = engine.db.execute(
            "SELECT id, project_id, title, status, completed_at, retry_count FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchall()
    return dict(rows[0]) if rows else None


def _has_table(store: TimingStore, name: str) -> bool:
    return store._has_table(name)


def _actual(store: TimingStore, task_id: str) -> dict[str, Any]:
    if not _has_table(store, "timing_spans"):
        return {
            "work_minutes": None,
            "wait_minutes": 0.0,
            "started_at": None,
            "ended_at": None,
            "end_state": None,
            "span_count": 0,
            "retries": 0,
            "wait_unclear": False,
        }
    spans = store.spans_for("task", task_id)
    total_work = 0.0
    total_wait = 0.0
    have_work = False
    for span in spans:
        waits = [(w["started_at"], w["ended_at"]) for w in store.waits_for(int(span["id"]))]
        work, wait = work_minutes(span["started_at"], span["ended_at"], waits)
        total_wait += wait
        if work is not None:
            have_work = True
            total_work += work
    first_start = next((s["started_at"] for s in spans if s.get("started_at")), None)
    last_end = None
    for span in reversed(spans):
        if span.get("ended_at"):
            last_end = span["ended_at"]
            break
    last_state = spans[-1]["end_state"] if spans else None
    return {
        "work_minutes": round(total_work, 2) if have_work else None,
        "wait_minutes": round(total_wait, 2),
        "started_at": first_start,
        "ended_at": last_end,
        "end_state": last_state,
        "span_count": len(spans),
        "retries": max(0, len(spans) - 1),
        "wait_unclear": any(bool(s.get("wait_unclear")) for s in spans),
    }


def _task_timing(store: TimingStore, engine: Any, task_id: str) -> dict[str, Any] | None:
    row = _task_row(engine, task_id)
    if row is None:
        return None
    task_type = row.get("task_type") or "other"
    size_class = row.get("size_class")
    est = _stored_estimate(store, task_id)
    if est is None:
        est = estimate_task(store, task_type, size_class)
    return {
        "task_id": task_id,
        "project_id": row.get("project_id"),
        "task_type": task_type,
        "size_class": size_class,
        "status": row.get("status"),
        "estimate": est,
        "actual": _actual(store, task_id),
    }


@router.get("/timing/summary")
def timing_summary(
    request: Request,
    authorization: str | None = Header(default=None),
    token: str = "",
) -> dict[str, Any]:
    """Medians per task type (and size group when it has enough rows)."""
    engine = get_engine()
    _auth(engine, authorization, token, request)
    store = _read_store(engine)
    try:
        day = datetime.now(UTC).date()
        groups: list[dict[str, Any]] = []
        for task_type in TASK_TYPES:
            groups.append(estimate_task(store, task_type, None, as_of=day))
            for size in SIZE_CLASSES:
                est = estimate_task(store, task_type, size, as_of=day)
                if est["group_used"] == "size":
                    groups.append(est)
        return {
            "as_of": day.isoformat(),
            "window": "last 180 days, up to 30 rows",
            "groups": groups,
            "states": store.state_counts(),
            "unmatched_approvals": store.unmatched_approval_count(),
        }
    finally:
        store.close()


@router.get("/timing/tasks/{task_id}")
def timing_task(
    task_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    token: str = "",
) -> dict[str, Any]:
    engine = get_engine()
    _auth(engine, authorization, token, request)
    store = _read_store(engine)
    try:
        result = _task_timing(store, engine, task_id)
        if result is None:
            raise HTTPException(status_code=404, detail="task not found")
        return result
    finally:
        store.close()


@router.get("/timing/projects/{project_id}")
def timing_project(
    project_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    token: str = "",
) -> dict[str, Any]:
    engine = get_engine()
    _auth(engine, authorization, token, request)
    store = _read_store(engine)
    try:
        rows = engine.db.execute(
            "SELECT id FROM tasks WHERE project_id = ? ORDER BY created_at",
            (project_id,),
        ).fetchall()
        tasks = []
        for row in rows:
            item = _task_timing(store, engine, row["id"])
            if item is not None:
                tasks.append(item)
        return {"project_id": project_id, "tasks": tasks}
    finally:
        store.close()

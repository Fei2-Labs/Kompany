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

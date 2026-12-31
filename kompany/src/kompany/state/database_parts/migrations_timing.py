"""Task timing tables (#211). Additive and idempotent, like the other parts.

Three tables plus three optional task columns:

- ``timing_spans``: one row per measured interval (a task, a step, an agent
  run) or per imported timing-table row.
- ``timing_waits``: waiting time inside a span (approval, owner, pause,
  retry backoff, restart). An approval wait that cannot be tied to one task
  is stored with ``span_id`` NULL so it is counted apart.
- ``timing_estimates``: the estimate shown when a task was created. Written
  once and never changed, so estimate and actual can be compared later.

Nothing here reads or writes the ledger, approvals or budgets.
"""

from __future__ import annotations

import sqlite3

# Fixed lists. Changing them is a code change on purpose.
TASK_TYPES = (
    "doc-draft",
    "code-fix",
    "review",
    "test-run",
    "browser-login",
    "ledger-check",
    "investigation",
    "other",
)
SIZE_CLASSES = ("S", "M", "L", "XL")
SIZE_UNIT_NAMES = ("chars", "files", "tests", "lines", "rows", "items")
WHO_ROLES = ("ceo", "cos", "cfo", "cto", "cmo", "cro", "ciso", "orca", "other")
SUBJECT_KINDS = ("task", "step", "agent_run", "external")
END_STATES = ("done", "failed", "cancelled", "crashed", "open")
ORIGINS = ("engine", "import")
BASES = ("measured", "bound", "estimated", "unmeasured")
WAIT_KINDS = ("approval", "owner", "pause", "retry_backoff", "restart")


def _in_list(column: str, values: tuple[str, ...], *, nullable: bool = False) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    check = f"{column} IN ({quoted})"
    return f"({column} IS NULL OR {check})" if nullable else check


def run_migrations_timing(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS timing_spans (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               subject_kind TEXT NOT NULL CHECK ({_in_list('subject_kind', SUBJECT_KINDS)}),
               subject_id TEXT,
               parent_id INTEGER,
               project_id TEXT,
               task_type TEXT NOT NULL DEFAULT 'other'
                   CHECK ({_in_list('task_type', TASK_TYPES)}),
               size_class TEXT CHECK ({_in_list('size_class', SIZE_CLASSES, nullable=True)}),
               size_units REAL,
               size_unit_name TEXT
                   CHECK ({_in_list('size_unit_name', SIZE_UNIT_NAMES, nullable=True)}),
               who_role TEXT CHECK ({_in_list('who_role', WHO_ROLES, nullable=True)}),
               span_date TEXT,
               date_inferred INTEGER NOT NULL DEFAULT 0,
               started_at TEXT,
               ended_at TEXT,
               minutes REAL,
               end_state TEXT NOT NULL DEFAULT 'open'
                   CHECK ({_in_list('end_state', END_STATES)}),
               origin TEXT NOT NULL DEFAULT 'engine' CHECK ({_in_list('origin', ORIGINS)}),
               basis TEXT NOT NULL DEFAULT 'measured' CHECK ({_in_list('basis', BASES)}),
               wait_unclear INTEGER NOT NULL DEFAULT 0,
               import_key TEXT UNIQUE,
               run_id TEXT,
               created_at TEXT NOT NULL DEFAULT (datetime('now'))
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_timing_spans_subject "
        "ON timing_spans(subject_kind, subject_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_timing_spans_type "
        "ON timing_spans(task_type, size_class, span_date)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_timing_spans_open "
        "ON timing_spans(end_state) WHERE end_state = 'open'"
    )
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS timing_waits (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               span_id INTEGER,
               project_id TEXT,
               wait_kind TEXT NOT NULL CHECK ({_in_list('wait_kind', WAIT_KINDS)}),
               ref_id TEXT,
               started_at TEXT NOT NULL,
               ended_at TEXT
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_timing_waits_span ON timing_waits(span_id)"
    )
    # One wait per (kind, source row, span); unmatched approvals use span 0.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_timing_waits_ref "
        "ON timing_waits(wait_kind, ref_id, COALESCE(span_id, 0)) "
        "WHERE ref_id IS NOT NULL"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS timing_estimates (
               task_id TEXT PRIMARY KEY,
               task_type TEXT NOT NULL DEFAULT 'other',
               size_class TEXT,
               suggested_minutes REAL,
               n_rows INTEGER NOT NULL DEFAULT 0,
               n_under_1_min INTEGER NOT NULL DEFAULT 0,
               earliest_date TEXT,
               group_used TEXT NOT NULL DEFAULT 'type',
               window_text TEXT NOT NULL,
               basis_text TEXT NOT NULL,
               made_at TEXT NOT NULL DEFAULT (datetime('now'))
           )"""
    )

    for col, defn in [
        ("started_at", "TEXT"),
        ("task_type", "TEXT"),
        ("size_class", "TEXT"),
    ]:
        try:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {defn}")
        except sqlite3.OperationalError:
            pass  # column already exists

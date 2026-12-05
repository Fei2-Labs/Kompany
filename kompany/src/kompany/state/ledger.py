"""Company ledger — tracks all financial transactions including AI costs."""

from __future__ import annotations

from kompany.core.run_context import current_run_id
from kompany.state.database import Database
from kompany.state.models import LedgerCategory, LedgerEntry


class Ledger:
    """Financial ledger backed by SQLite."""

    def __init__(self, db: Database):
        self.db = db

    def get_balance(self) -> float:
        row = self.db.execute(
            "SELECT balance_after FROM ledger ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return float(row["balance_after"]) if row else 0.0

    def spent_for_project(self, project_id: str) -> float:
        """Net spend against a project's envelope (positive number).

        Nets the project-tagged expense rows against project-tagged
        refunds. Income rows are excluded — revenue belongs to the
        company balance, not back into the project's allocation.
        """
        row = self.db.execute(
            """SELECT COALESCE(SUM(amount), 0.0) AS total
               FROM ledger
               WHERE project_id = ? AND category != 'income'""",
            (project_id,),
        ).fetchone()
        net = float(row["total"] or 0.0) if row else 0.0
        return max(0.0, -net)

    def record(
        self,
        amount: float,
        description: str,
        category: LedgerCategory,
        directive_id: str | None = None,
        project_id: str | None = None,
        approved_by: str | None = None,
        run_id: str | None = None,
    ) -> LedgerEntry:
        rid = run_id if run_id is not None else current_run_id()
        # The new balance is computed inside the INSERT itself. Reading the
        # balance first and inserting second let two writers (two threads,
        # or the daemon and a CLI process) start from the same balance, so
        # one amount went missing from the running balance.
        with self.db.locked():
            inserted = self.db.execute(
                """INSERT INTO ledger
                   (amount, balance_after, description, category,
                    directive_id, project_id, approved_by, run_id)
                   VALUES (?, COALESCE((SELECT balance_after FROM ledger
                                        ORDER BY id DESC LIMIT 1), 0.0) + ?,
                           ?, ?, ?, ?, ?, ?)""",
                (amount, amount, description, category.value,
                 directive_id, project_id, approved_by, rid),
            )
            self.db.commit()
            row = self.db.execute(
                "SELECT balance_after FROM ledger WHERE id = ?",
                (inserted.lastrowid,),
            ).fetchone()
        balance = float(row["balance_after"])
        return LedgerEntry(
            amount=amount,
            balance_after=balance,
            description=description,
            category=category,
            directive_id=directive_id,
            project_id=project_id,
            approved_by=approved_by,
        )

    def record_ai_cost(
        self,
        amount_usd: float,
        description: str,
        directive_id: str | None = None,
        run_id: str | None = None,
        project_id: str | None = None,
    ) -> LedgerEntry:
        """Record an AI/LLM cost as a real operational expense.

        ``project_id`` (optional) tags the expense against a project's
        budget envelope — used by harness vehicle results booked through
        ``CostTracker.record_external``.
        """
        return self.record(
            amount=-abs(amount_usd),
            description=f"AI: {description}",
            category=LedgerCategory.AI_COST,
            directive_id=directive_id,
            project_id=project_id,
            approved_by="auto",
            run_id=run_id,
        )

    def get_totals(self) -> dict[str, float]:
        """Get totals by category."""
        rows = self.db.execute(
            "SELECT category, SUM(amount) as total FROM ledger GROUP BY category"
        ).fetchall()
        return {row["category"]: float(row["total"]) for row in rows}

    def get_recent(self, limit: int = 10) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM ledger ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def recent_burn_rate(self, window_hours: int = 24) -> float:
        """Return burn (USD/hour) averaged over the last ``window_hours``.

        Burn is computed from negative ``amount`` rows (expenses) inside
        the window, divided by the window length. Returns ``0.0`` when no
        expenses are recorded — callers (e.g. the watchdog's runway
        scanner) treat ``0.0`` as "not enough signal yet".
        """
        if window_hours <= 0:
            raise ValueError("window_hours must be > 0")
        row = self.db.execute(
            """SELECT COALESCE(SUM(amount), 0.0) AS total
               FROM ledger
               WHERE amount < 0
                 AND timestamp >= datetime('now', ?)""",
            (f"-{int(window_hours)} hours",),
        ).fetchone()
        total_expense = float(row["total"] or 0.0) if row else 0.0
        # Expenses are negative; flip to a positive burn magnitude.
        return abs(total_expense) / float(window_hours)

    def spent_in_window(self, days: int = 7) -> float:
        """Total expenses (positive magnitude, USD) booked in the last
        ``days`` days — every negative ``amount`` row regardless of
        category. ``0.0`` when nothing was spent."""
        if days <= 0:
            raise ValueError("days must be > 0")
        row = self.db.execute(
            """SELECT COALESCE(SUM(amount), 0.0) AS total
               FROM ledger
               WHERE amount < 0
                 AND timestamp >= datetime('now', ?)""",
            (f"-{int(days)} days",),
        ).fetchone()
        return abs(float(row["total"] or 0.0)) if row else 0.0

    def revenue_in_window(self, days: int = 7) -> float:
        """Revenue (USD) booked in the last ``days`` days: positive rows in
        the ``income`` category, excluding founder capital deposits (booked
        with ``approved_by='master'`` by ``initialize_company`` / templates).
        Refunds and allocations live in other categories and never count.
        ``0.0`` when none — the engine does not book sales revenue yet."""
        if days <= 0:
            raise ValueError("days must be > 0")
        row = self.db.execute(
            """SELECT COALESCE(SUM(amount), 0.0) AS total
               FROM ledger
               WHERE amount > 0
                 AND category = ?
                 AND COALESCE(approved_by, '') != 'master'
                 AND timestamp >= datetime('now', ?)""",
            (LedgerCategory.INCOME.value, f"-{int(days)} days"),
        ).fetchone()
        return float(row["total"] or 0.0) if row else 0.0

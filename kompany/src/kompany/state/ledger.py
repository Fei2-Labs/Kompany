"""Company ledger — tracks all financial transactions including AI costs."""

from __future__ import annotations

import sqlite3
from typing import Any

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
        external_id: str | None = None,
        source: str | None = None,
        currency: str | None = None,
        original_amount: float | None = None,
        refund_of: str | None = None,
        timestamp: str | None = None,
        commit: bool = True,
    ) -> LedgerEntry:
        """Append one row. ``external_id`` / ``source`` / ``currency`` /
        ``original_amount`` / ``refund_of`` are the sales-revenue metadata
        (#138); ``timestamp`` (``YYYY-MM-DD HH:MM:SS`` UTC) back-dates a
        booking to when the sale happened. ``commit=False`` leaves the
        transaction open for a caller that writes several rows at once."""
        rid = run_id if run_id is not None else current_run_id()
        # The new balance is computed inside the INSERT itself. Reading the
        # balance first and inserting second let two writers (two threads,
        # or the daemon and a CLI process) start from the same balance, so
        # one amount went missing from the running balance.
        with self.db.locked():
            inserted = self.db.execute(
                """INSERT INTO ledger
                   (amount, balance_after, description, category,
                    directive_id, project_id, approved_by, run_id,
                    external_id, source, currency, original_amount,
                    refund_of, timestamp)
                   VALUES (?, COALESCE((SELECT balance_after FROM ledger
                                        ORDER BY id DESC LIMIT 1), 0.0) + ?,
                           ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           COALESCE(?, datetime('now')))""",
                (amount, amount, description, category.value,
                 directive_id, project_id, approved_by, rid,
                 external_id, source, currency, original_amount,
                 refund_of, timestamp),
            )
            if commit:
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

    def find_by_external_id(
        self, project_id: str, external_id: str
    ) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM ledger WHERE project_id = ? AND external_id = ?",
            (project_id, external_id),
        ).fetchone()
        return dict(row) if row else None

    def book_once(
        self,
        project_id: str,
        external_id: str,
        **record_kwargs: Any,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a row keyed by ``(project_id, external_id)`` at most once.

        Returns ``(row, created)``. A repeat returns the existing row
        untouched. The check and the insert run inside ``db.locked()`` and a
        unique index backs them across processes (daemon + CLI), so two
        concurrent bookings of one order cannot both land. The insert itself
        is :meth:`record`, which computes ``balance_after`` under the lock.
        """
        with self.db.locked():
            existing = self.find_by_external_id(project_id, external_id)
            if existing:
                return existing, False
            try:
                self.record(
                    project_id=project_id, external_id=external_id, **record_kwargs
                )
            except sqlite3.IntegrityError:
                existing = self.find_by_external_id(project_id, external_id)
                if existing:
                    return existing, False
                raise
            return self.find_by_external_id(project_id, external_id), True  # type: ignore[return-value]

    def book_paid_expense(
        self,
        project_id: str,
        external_id: str,
        amount: float,
        description: str,
        approved_by: str,
        owed_to_founder: bool = False,
        timestamp: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Book money that is already spent, at most once per ``external_id``.

        No envelope or balance check: callers must hold a founder approval
        (``core/paid_expense.py``). With ``owed_to_founder`` the matching
        ``founder_advance`` row lands in the same transaction, so an expense
        can never be booked without its debt. That row carries no project:
        it would otherwise cancel the expense in the project's spend.
        """
        with self.db.locked():
            existing = self.find_by_external_id(project_id, external_id)
            if existing:
                return existing, False
            try:
                self.record(
                    amount=-abs(amount),
                    description=description,
                    category=LedgerCategory.EXPENSE,
                    project_id=project_id,
                    approved_by=approved_by,
                    external_id=external_id,
                    timestamp=timestamp,
                    commit=False,
                )
                if owed_to_founder:
                    self.record(
                        amount=abs(amount),
                        description=f"Owed to the founder: {description}",
                        category=LedgerCategory.FOUNDER_ADVANCE,
                        approved_by=approved_by,
                        external_id=f"{project_id}:{external_id}",
                        timestamp=timestamp,
                        commit=False,
                    )
                self.db.commit()
            except Exception as exc:
                self.db.conn.rollback()
                existing = self.find_by_external_id(project_id, external_id)
                if existing and isinstance(exc, sqlite3.IntegrityError):
                    return existing, False  # another process booked it first
                raise
            return self.find_by_external_id(project_id, external_id), True  # type: ignore[return-value]

    def owed_to_founder(self) -> float:
        """What the company owes the founder for privately paid expenses."""
        row = self.db.execute(
            "SELECT COALESCE(SUM(amount), 0.0) AS total FROM ledger WHERE category = ?",
            (LedgerCategory.FOUNDER_ADVANCE.value,),
        ).fetchone()
        return float(row["total"] or 0.0)

    def revenue_for_project(self, project_id: str) -> dict[str, float]:
        """Sales revenue booked against a project: ``gross`` (positive
        income rows), ``refunded`` (negative income rows, positive number)
        and ``net``. Founder capital (``approved_by='master'``) is excluded."""
        row = self.db.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN amount > 0 THEN amount END), 0.0) AS gross,
                 COALESCE(SUM(CASE WHEN amount < 0 THEN -amount END), 0.0) AS refunded
               FROM ledger
               WHERE project_id = ? AND category = 'income'
                 AND COALESCE(approved_by, '') != 'master'""",
            (project_id,),
        ).fetchone()
        gross = float(row["gross"] or 0.0)
        refunded = float(row["refunded"] or 0.0)
        return {"gross": gross, "refunded": refunded, "net": gross - refunded}

    def total_sales_revenue(self) -> float:
        """Net sales revenue over all time (capital deposits excluded)."""
        row = self.db.execute(
            """SELECT COALESCE(SUM(amount), 0.0) AS total FROM ledger
               WHERE category = 'income' AND COALESCE(approved_by, '') != 'master'"""
        ).fetchone()
        return float(row["total"] or 0.0)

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
        """Recurring cost in USD/hour: AI usage plus the subscription fee.

        AI cost is averaged over the last ``window_hours``. The subscription
        fee is booked once per calendar month, so the current fee is the
        latest booking of the last 31 days, spread over 30 days; two monthly
        bookings close together are still one monthly fee. Other expenses
        are left out: they have already lowered the cash balance, and one
        evening of booking old invoices must not read as a daily cost.
        Returns ``0.0`` when nothing recurring was booked.
        """
        if window_hours <= 0:
            raise ValueError("window_hours must be > 0")
        # shortcut: a regular bill booked as a plain expense is not projected;
        # needs a "recurring" mark on ledger rows.
        with self.db.read_snapshot():
            ai = self.db.execute(
                """SELECT COALESCE(SUM(amount), 0.0) AS total
                   FROM ledger
                   WHERE amount < 0 AND category = ?
                     AND timestamp >= datetime('now', ?)""",
                (LedgerCategory.AI_COST.value, f"-{int(window_hours)} hours"),
            ).fetchone()
            fee = self.db.execute(
                """SELECT amount FROM ledger
                   WHERE amount < 0 AND category = ?
                     AND timestamp >= datetime('now', '-31 days')
                   ORDER BY timestamp DESC, id DESC LIMIT 1""",
                (LedgerCategory.SUBSCRIPTION_FEE.value,),
            ).fetchone()
        rate = abs(float(ai["total"] or 0.0)) / window_hours
        if fee is not None:
            rate += abs(float(fee["amount"])) / (30 * 24)
        return rate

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
        """Net sales revenue (USD) booked in the last ``days`` days: the
        ``income`` category (sales are positive rows, refunds negative rows),
        excluding founder capital deposits (booked with
        ``approved_by='master'`` by ``initialize_company`` / templates).
        Never below ``0.0``."""
        if days <= 0:
            raise ValueError("days must be > 0")
        row = self.db.execute(
            """SELECT COALESCE(SUM(amount), 0.0) AS total
               FROM ledger
               WHERE category = ?
                 AND COALESCE(approved_by, '') != 'master'
                 AND timestamp >= datetime('now', ?)""",
            (LedgerCategory.INCOME.value, f"-{int(days)} days"),
        ).fetchone()
        return max(0.0, float(row["total"] or 0.0)) if row else 0.0

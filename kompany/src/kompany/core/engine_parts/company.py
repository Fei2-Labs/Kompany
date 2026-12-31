"""Company init + project budget envelopes.

Extracted verbatim from core/engine.py (ADR-0003 split).
"""

from __future__ import annotations


from datetime import UTC, datetime, timedelta

from kompany.state.models import LedgerCategory


def ledger_stamp(occurred_at: str | None) -> str | None:
    """ISO 8601 time to the ledger's UTC ``timestamp`` format.

    Money on the ledger has already moved, so a time in the future is
    refused; one day is left for time zones."""
    if not occurred_at:
        return None
    try:
        parsed = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            f"occurred_at {occurred_at!r} is not a valid ISO 8601 timestamp"
        ) from exc
    if parsed > datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1):
        raise ValueError(f"occurred_at {occurred_at!r} is in the future")
    return parsed.isoformat(sep=" ", timespec="seconds")


class CompanyLifecycleMixin:
    def initialize_company(
        self,
        name: str,
        capital: float,
        goal: str = "",
        time_horizon: str = "",
        exclusions: str = "",
    ) -> None:
        """Initialize a new Kompany with starting capital."""
        self.settings.company_name = name
        self.settings.company_goal = goal
        self.settings.company_stage = "solo"
        self.settings.company_time_horizon = time_horizon
        self.settings.company_exclusions = exclusions
        for key, value in [
            ("company_name", name),
            ("company_goal", goal),
            ("company_stage", "solo"),
            ("company_time_horizon", time_horizon),
            ("company_exclusions", exclusions),
        ]:
            self.db.execute(
                """INSERT INTO company_config (key, value, updated_at)
                   VALUES (?, ?, datetime('now'))
                   ON CONFLICT(key) DO UPDATE SET
                     value = excluded.value, updated_at = excluded.updated_at""",
                (key, value),
            )
        self.db.commit()
        # Record initial capital
        if capital > 0:
            self.ledger.record(
                amount=capital,
                description=f"Initial capital for {name}",
                category=LedgerCategory.INCOME,
                approved_by="master",
            )

    # ------------------------------------------------------------------
    # Per-project budget envelopes
    #
    # A project's budget is an EARMARK of the company treasury, not a
    # transfer: funding moves nothing in the ledger (total assets stay
    # consolidated), it just reserves headroom. Spending against a
    # project writes a project-tagged ledger expense, which shrinks the
    # company balance and the envelope at the same time.
    # ------------------------------------------------------------------

    def project_budget(self, project_id: str) -> dict:
        """Funded / spent / remaining for one project's envelope."""
        project = self.projects.get(project_id)
        if project is None:
            raise ValueError(f"Unknown project {project_id!r}")
        spent = self.ledger.spent_for_project(project_id)
        revenue = self.ledger.revenue_for_project(project_id)
        return {
            "project_id": project.id,
            "name": project.name,
            "funded": project.funded_amount,
            "spent": spent,
            "remaining": project.funded_amount - spent,
            # Sales revenue (#138). Revenue never refills the envelope
            # ("remaining" is unchanged); "net" is revenue minus spend.
            "revenue": revenue["gross"],
            "refunded": revenue["refunded"],
            "revenue_net": revenue["net"],
            "net": revenue["net"] - spent,
        }

    def unallocated_treasury(self) -> float:
        """Company balance minus every active project's unspent envelope."""
        balance = self.ledger.get_balance()
        reserved = 0.0
        for project in self.projects.list_active():
            spent = self.ledger.spent_for_project(project.id)
            reserved += max(0.0, project.funded_amount - spent)
        return balance - reserved

    def fund_project(self, project_id: str, amount: float) -> dict:
        """Earmark treasury into a project's envelope.

        Rejects allocations that would promise more than the company
        actually holds (sum of unspent envelopes must stay <= balance).
        """
        if amount <= 0:
            raise ValueError("funding amount must be > 0")
        if self.projects.get(project_id) is None:
            raise ValueError(f"Unknown project {project_id!r}")
        free = self.unallocated_treasury()
        if amount > free:
            raise ValueError(
                f"Insufficient unallocated treasury: requested €{amount:.2f}, "
                f"free €{free:.2f} (balance minus active envelopes)"
            )
        self.projects.add_funding(project_id, amount)
        self.audit.record(
            "project.funded",
            f"Earmarked €{amount:.2f} into project envelope",
            detail={"project_id": project_id, "amount": amount},
        )
        return self.project_budget(project_id)

    def record_project_expense(
        self,
        project_id: str,
        amount: float,
        description: str,
        approved_by: str = "master",
    ) -> dict:
        """Record a real expense against a project's envelope, gated.

        Refuses to overdraw the envelope — per-project budgets are
        isolated even though all cash sits in one consolidated ledger.
        """
        if amount <= 0:
            raise ValueError("expense amount must be > 0")
        budget = self.project_budget(project_id)
        if amount > budget["remaining"]:
            raise ValueError(
                f"Envelope overdraw: project {project_id} has "
                f"€{budget['remaining']:.2f} remaining, expense is €{amount:.2f}"
            )
        self.ledger.record(
            amount=-abs(amount),
            description=description,
            category=LedgerCategory.EXPENSE,
            project_id=project_id,
            approved_by=approved_by,
        )
        return self.project_budget(project_id)

    def request_paid_expense(
        self,
        project_id: str,
        amount: float,
        description: str,
        receipt: str,
        paid_by_founder: bool = False,
        occurred_at: str | None = None,
    ) -> dict:
        """File an approval to book an expense that is already paid (#183).

        Nothing reaches the ledger until the founder approves the card.
        Money that is not spent yet goes through
        :meth:`record_project_expense`, which keeps the envelope limit.
        """
        from kompany.core.paid_expense import request_paid_expense

        return request_paid_expense(
            self, project_id, amount, description, receipt,
            paid_by_founder=paid_by_founder, occurred_at=occurred_at,
        )

    def request_project_create(
        self,
        name: str,
        project_type: str = "revenue",
        budget: float = 0.0,
    ) -> dict:
        """File an approval to create a ledger-only project (#142).

        No project row, task or AI call happens here; the project is
        created only when the founder approves the ``project_create`` card.
        """
        from kompany.core.bare_project import request_project_create

        return request_project_create(self, name, project_type, budget)

    def book_revenue(
        self,
        project_id: str,
        amount: float,
        description: str,
        external_id: str,
        source: str = "manual",
        currency: str = "EUR",
        original_amount: float | None = None,
        occurred_at: str | None = None,
    ) -> dict:
        """Book already-received sales revenue against a project (#138).

        Writes an ``income`` row. ``amount`` is the EUR value that reached
        the company; ``currency`` / ``original_amount`` record what the
        customer paid when that was not EUR (no FX conversion is done here).
        Idempotent per ``(project, external_id)``: booking the same order
        again is a no-op that returns the existing row (``created: False``).
        Not spending, so there is no approval gate; the booking is
        audit-logged with its ``source``. Use :meth:`refund_revenue` to
        reverse an order.
        """
        if amount <= 0:
            raise ValueError("revenue amount must be > 0")
        return self._book_income(
            project_id, amount, description, external_id, source,
            currency, original_amount, occurred_at, refund_of=None,
        )

    def refund_revenue(
        self,
        project_id: str,
        external_id: str,
        amount: float | None = None,
        description: str = "",
        source: str = "manual",
        refund_id: str | None = None,
        currency: str = "EUR",
        original_amount: float | None = None,
        occurred_at: str | None = None,
    ) -> dict:
        """Refund / chargeback for a booked order: a negative ``income`` row
        linked to the order by ``refund_of``. ``amount`` defaults to the
        remaining un-refunded value of the order and may never exceed it.
        Idempotent per ``(project, refund key)`` where the key is
        ``<order>:refund`` or ``<order>:refund:<refund_id>`` (use
        ``refund_id`` for partial refunds of one order). Once a refund row
        is reversed to zero, the next refund under the same key books a new
        row that points at it with ``rebooks_id``.
        """
        # Limit and booking in one transaction, so no other refund or reversal
        # of this order lands in between.
        with self.db.write_transaction():
            original = self.ledger.find_by_external_id(project_id, external_id)
            if original is None or original["category"] != LedgerCategory.INCOME.value \
                    or original["amount"] <= 0:
                raise ValueError(
                    f"No booked order {external_id!r} on project {project_id!r}"
                )
            key = f"{external_id}:refund" + (f":{refund_id}" if refund_id else "")
            tail = self._refund_tail(project_id, key)
            if tail is not None and self.ledger.open_amount(tail) > 1e-9:
                return {"created": False, "entry": tail,
                        "budget": self.project_budget(project_id)}
            # Less earlier refunds and reversals (#210) of this order.
            remaining = self.ledger.open_amount(original)
            value = remaining if amount is None else amount
            if value > remaining + 0.005:
                raise ValueError(
                    f"Refund €{value:.2f} exceeds the unrefunded €{remaining:.2f} "
                    f"of order {external_id}"
                )
            value = min(value, remaining)
            if value <= 1e-9:
                raise ValueError("refund amount must be > 0 (order already fully refunded or reversed)")
            return self._book_income(
                project_id, -abs(value), description or f"Refund of order {external_id}",
                key if tail is None else f"{key}:rebook:{tail['id']}",
                source, currency, original_amount, occurred_at,
                refund_of=external_id,
                rebooks_id=tail["id"] if tail else None,
            )

    def _refund_tail(self, project_id: str, key: str) -> dict | None:
        """The last refund row booked under ``key``: the original row or its
        latest rebooking after an earlier one was reversed."""
        row = self.ledger.find_by_external_id(project_id, key)
        if row is None:
            return None
        while True:
            nxt = self.db.execute(
                "SELECT * FROM ledger WHERE project_id = ? AND rebooks_id = ? "
                "ORDER BY id LIMIT 1",
                (project_id, row["id"]),
            ).fetchone()
            if nxt is None:
                return row
            row = dict(nxt)

    def _book_income(
        self, project_id, amount, description, external_id, source,
        currency, original_amount, occurred_at, refund_of, rebooks_id=None,
    ) -> dict:
        if self.projects.get(project_id) is None:
            raise ValueError(f"Unknown project {project_id!r}")
        external_id = (external_id or "").strip()
        if not external_id:
            raise ValueError("external_id (order id) is required")
        source = (source or "manual").strip() or "manual"
        currency = (currency or "EUR").strip().upper()
        if original_amount is not None and currency == "EUR":
            original_amount = None
        if original_amount is not None:
            original_amount = -abs(original_amount) if refund_of else abs(original_amount)
        stamp = ledger_stamp(occurred_at)
        entry, created = self.ledger.book_once(
            project_id, external_id,
            amount=amount,
            description=description,
            category=LedgerCategory.INCOME,
            approved_by="auto",
            source=source,
            currency=currency,
            original_amount=original_amount,
            refund_of=refund_of,
            timestamp=stamp,
            rebooks_id=rebooks_id,
        )
        if created:
            self.audit.record(
                "ledger.refund" if refund_of else "ledger.revenue",
                f"{'Refunded' if refund_of else 'Booked'} €{abs(amount):.2f} "
                f"({source}) order {external_id}",
                detail={
                    "project_id": project_id, "amount": amount,
                    "external_id": external_id, "source": source,
                    "currency": currency, "original_amount": original_amount,
                    "refund_of": refund_of, "ledger_id": entry["id"],
                },
                project_id=project_id,
            )
        return {"created": created, "entry": entry,
                "budget": self.project_budget(project_id)}

    def abandon_project(self, project_id: str, reason: str = "") -> dict:
        """Abandon a plan (#10) — the single logic home for all surfaces.

        Effects (idempotent on an already-terminal project):
        * project → ``cancelled`` (terminal)
        * unfinished tasks (pending/active) → ``cancelled``
        * pending/snoozed approval cards tied to the project → withdrawn
        * the unspent envelope is RELEASED back to the treasury. Funding
          is an EARMARK (``unallocated_treasury`` reserves only ACTIVE
          projects), so leaving ``active`` releases it implicitly — no
          ledger row is written (a refund row would double-count cash
          that never left the balance). The released amount is audited.
        * AI cost already spent is real and stays in the ledger.
        """
        row = self.db.execute(
            "SELECT id, status FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"Project '{project_id}' not found")
        current = row["status"]
        reason = reason or "founder abandoned the plan"
        if current in ("completed", "cancelled", "failed"):
            return {
                "id": project_id, "status": current,
                "previous_status": current, "cancelled": False,
                "tasks_stopped": 0, "approvals_withdrawn": 0,
                "envelope_released": 0.0, "note": "already terminal",
            }

        # Envelope release amount BEFORE flipping status (audit truth).
        spent = self.ledger.spent_for_project(project_id)
        project = self.projects.get(project_id)
        funded = project.funded_amount if project else 0.0
        released = max(0.0, funded - spent)

        self.db.execute(
            "UPDATE projects SET status = 'cancelled', "
            "updated_at = datetime('now') WHERE id = ?", (project_id,),
        )
        stopped = self.db.execute(
            "UPDATE tasks SET status = 'cancelled', "
            "updated_at = datetime('now') "
            "WHERE project_id = ? AND status IN ('pending', 'active')",
            (project_id,),
        ).rowcount
        self.db.commit()

        # Withdraw open inbox cards for this project — a dead plan must
        # not keep asking the founder for money/decisions.
        withdrawn = 0
        for req in self.approvals.list_for_project(project_id):
            if req.status.value in ("pending", "snoozed"):
                self.approvals.cancel(
                    req.id,
                    reason=f"project abandoned: {reason}",
                    by_type="system",
                )
                withdrawn += 1

        self.audit.record(
            "project.cancelled",
            f"Founder abandoned the plan ({reason})",
            detail={
                "project_id": project_id, "previous_status": current,
                "tasks_stopped": stopped, "approvals_withdrawn": withdrawn,
                "envelope_released": released, "reason": reason,
            },
            project_id=project_id,
        )
        return {
            "id": project_id, "status": "cancelled",
            "previous_status": current, "cancelled": True,
            "tasks_stopped": stopped, "approvals_withdrawn": withdrawn,
            "envelope_released": released,
        }


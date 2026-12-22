"""CostEvent and CostSink: what a unit of work cost, recorded exactly once."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, Sequence

from ._validation import require_amount, require_currency, require_text, require_utc


@dataclass(frozen=True, slots=True, kw_only=True)
class CostEvent:
    """One charge from one provider.

    Invariants: provider, units and unit (e.g. 100 "tokens"), a non-negative
    amount with an explicit currency, attribution to a work item and/or a seat
    (at least one), and an idempotency key; a repeated key is recorded once.
    """

    id: str
    provider: str
    unit: str
    units: Decimal
    amount: Decimal
    currency: str
    occurred_at: datetime
    idempotency_key: str
    work_item_id: str | None = None
    seat_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("id", "provider", "unit", "idempotency_key"):
            require_text(getattr(self, name), f"CostEvent.{name}")
        require_amount(self.units, "CostEvent.units")
        require_amount(self.amount, "CostEvent.amount")
        require_currency(self.currency, "CostEvent.currency")
        require_utc(self.occurred_at, "CostEvent.occurred_at")
        if self.work_item_id is None and self.seat_id is None:
            raise ValueError("CostEvent needs a work_item_id and/or a seat_id")


class CostSink(Protocol):
    """Where cost events go (a ledger, a file, a meter).

    Rule: `record` is idempotent by `idempotency_key` — the first event wins and a
    duplicate changes nothing. `events` reads back what was recorded.
    """

    def record(self, event: CostEvent) -> bool:
        """Record the event; False if its idempotency key was already recorded."""

    def events(self) -> Sequence[CostEvent]: ...


class InMemoryCostSink:
    """Reference `CostSink`: thread-safe, process-local."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[str, CostEvent] = {}

    def record(self, event: CostEvent) -> bool:
        with self._lock:
            if event.idempotency_key in self._events:
                return False
            self._events[event.idempotency_key] = event
            return True

    def events(self) -> Sequence[CostEvent]:
        with self._lock:
            return tuple(self._events.values())

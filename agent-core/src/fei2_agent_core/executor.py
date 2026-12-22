"""ExecutorAdapter: how a claimed work item actually gets run."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol

from .roles import Seat, SeatKind
from .work import Claim, Receipt, ReceiptOutcome, WorkItem, WorkStore


class ExecutorAdapter(Protocol):
    """Runs a work item on behalf of a claim holder (native LLM, CLI harness, external bot).

    Contract: `execute` returns a Receipt for exactly the given item and claim,
    attributed to the claim's holder, with an idempotency key derived from the
    claim — the same claim always yields the same key, different claims never do.
    It is only ever called with a claim the caller already won (see `run_claimed`).
    """

    kind: SeatKind

    def execute(self, item: WorkItem, claim: Claim) -> Receipt: ...


class InMemoryExecutor:
    """Reference `ExecutorAdapter`: runs a handler in-process.

    The handler returns a detail string for success; an exception becomes a FAILED receipt.
    """

    def __init__(
        self,
        *,
        kind: SeatKind = SeatKind.NATIVE,
        handler: Callable[[WorkItem, Claim], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.kind = kind
        self._handler = handler or (lambda item, claim: "")
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.calls = 0

    def execute(self, item: WorkItem, claim: Claim) -> Receipt:
        self.calls += 1
        try:
            detail, outcome = self._handler(item, claim), ReceiptOutcome.SUCCEEDED
        except Exception as exc:  # the failure is the receipt, not a crash
            detail, outcome = f"{type(exc).__name__}: {exc}", ReceiptOutcome.FAILED
        return Receipt(
            id=f"receipt-{claim.id}",
            work_item_id=item.id,
            claim_id=claim.id,
            holder_seat_id=claim.holder.id,
            outcome=outcome,
            finished_at=self._clock(),
            idempotency_key=f"receipt:{claim.id}",
            detail=detail,
        )


def run_claimed(
    store: WorkStore,
    adapter: ExecutorAdapter,
    item: WorkItem,
    seat: Seat,
    *,
    now: datetime,
    lease: timedelta,
    idempotency_key: str,
) -> Receipt | None:
    """Claim `item` for `seat`, and only if that succeeds, execute and record the receipt.

    Returns None, without calling the adapter, when the claim was lost or the call
    is only a replay of an earlier claim (a retry with the same key never runs the
    work a second time; the lease is what recovers a run that died). If the adapter
    raises, the claim is left to expire so the item can be reclaimed with a new key.
    """
    if adapter.kind is not seat.kind:
        raise ValueError(f"a {adapter.kind} adapter cannot run a {seat.kind} seat")
    result = store.claim(item.id, seat, now=now, lease=lease, idempotency_key=idempotency_key)
    if result.claim is None or result.replayed:
        return None
    receipt = adapter.execute(item, result.claim)
    store.record_receipt(receipt)
    return receipt

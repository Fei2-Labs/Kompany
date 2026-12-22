"""Contract checks for `ExecutorAdapter` implementations.

Each check takes a zero-argument factory returning a fresh adapter; the adapter's
own `kind` decides what kind of seat the checks build.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Callable

from ..executor import ExecutorAdapter
from ..roles import SeatKind
from ..work import Claim, ReceiptOutcome
from ._fixtures import HOUR, T0, check, seat, work_item

ExecutorFactory = Callable[[], ExecutorAdapter]


def _claim(adapter: ExecutorAdapter, claim_id: str, key: str, seat_id: str = "s1") -> Claim:
    return Claim(
        id=claim_id, work_item_id="w1", holder=seat(seat_id, adapter.kind),
        leased_at=T0, expires_at=T0 + HOUR, idempotency_key=key,
    )


def check_declares_a_seat_kind(factory: ExecutorFactory) -> None:
    check(isinstance(factory().kind, SeatKind), "an adapter declares which kind of seat it serves")


def check_receipt_matches_item_claim_and_holder(factory: ExecutorFactory) -> None:
    adapter = factory()
    claim = _claim(adapter, "c1", "k1")
    receipt = adapter.execute(work_item(), claim)
    check(receipt.work_item_id == "w1", "the receipt is for the executed work item")
    check(receipt.claim_id == "c1", "the receipt references the claim it ran under")
    check(receipt.holder_seat_id == "s1", "the receipt is attributed to the claim holder")
    check(isinstance(receipt.outcome, ReceiptOutcome), "the receipt carries an outcome")


def check_receipt_key_is_stable_per_claim(factory: ExecutorFactory) -> None:
    adapter = factory()
    first = adapter.execute(work_item(), _claim(adapter, "c1", "k1"))
    again = adapter.execute(work_item(), _claim(adapter, "c1", "k1"))
    other = adapter.execute(work_item(), _claim(adapter, "c2", "k2", seat_id="s2"))
    check(first.idempotency_key == again.idempotency_key, "re-running the same claim yields the same receipt key")
    check(first.idempotency_key != other.idempotency_key, "a different claim must yield a different receipt key")
    check(timedelta(0) == first.finished_at.utcoffset(), "receipt times are UTC")


EXECUTOR_CHECKS: dict[str, Callable[[ExecutorFactory], None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (
        check_declares_a_seat_kind,
        check_receipt_matches_item_claim_and_holder,
        check_receipt_key_is_stable_per_claim,
    )
}

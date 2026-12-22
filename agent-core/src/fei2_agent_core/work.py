"""WorkItem, Claim and Receipt: claim before execution, with lease and idempotency."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, Sequence

from ._validation import require_text, require_utc
from .roles import Seat


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkItem:
    """A unit of work that can be claimed and executed.

    Invariant: submitting the same `idempotency_key` twice yields one item.
    """

    id: str
    title: str
    created_at: datetime
    idempotency_key: str
    role_id: str | None = None

    def __post_init__(self) -> None:
        require_text(self.id, "WorkItem.id")
        require_text(self.title, "WorkItem.title")
        require_text(self.idempotency_key, "WorkItem.idempotency_key")
        require_utc(self.created_at, "WorkItem.created_at")


@dataclass(frozen=True, slots=True, kw_only=True)
class Claim:
    """The right to execute one work item, held by one seat until a lease expires.

    Invariant: has a holder, a lease that ends after it starts, and an
    idempotency key; replaying the same key returns this claim, not a new one.
    """

    id: str
    work_item_id: str
    holder: Seat
    leased_at: datetime
    expires_at: datetime
    idempotency_key: str

    def __post_init__(self) -> None:
        require_text(self.id, "Claim.id")
        require_text(self.work_item_id, "Claim.work_item_id")
        require_text(self.idempotency_key, "Claim.idempotency_key")
        if not isinstance(self.holder, Seat):
            raise ValueError("Claim.holder must be a Seat")
        require_utc(self.leased_at, "Claim.leased_at")
        require_utc(self.expires_at, "Claim.expires_at")
        if self.expires_at <= self.leased_at:
            raise ValueError("Claim.expires_at must be after Claim.leased_at")

    def is_live(self, now: datetime) -> bool:
        """True until the lease expires, whatever `now` the asker's clock reports.

        Deliberately ignores `leased_at`: callers' clocks are not synchronised, so a
        caller whose `now` is slightly before this claim was made must still see it
        as held. Treating it as dead would let a second seat win the same item.
        """
        require_utc(now, "now")
        return now < self.expires_at


class ReceiptOutcome(StrEnum):
    SUCCEEDED = "succeeded"  # closes the work item: it cannot be claimed again
    FAILED = "failed"  # the item can be claimed again


@dataclass(frozen=True, slots=True, kw_only=True)
class Receipt:
    """Proof that a claim holder finished (or failed) a work item.

    Invariant: references the claim it was executed under, and carries an
    idempotency key; a store records one receipt per key.
    """

    id: str
    work_item_id: str
    claim_id: str
    holder_seat_id: str
    outcome: ReceiptOutcome
    finished_at: datetime
    idempotency_key: str
    detail: str = ""

    def __post_init__(self) -> None:
        for name in ("id", "work_item_id", "claim_id", "holder_seat_id", "idempotency_key"):
            require_text(getattr(self, name), f"Receipt.{name}")
        if not isinstance(self.outcome, ReceiptOutcome):
            raise ValueError("Receipt.outcome must be a ReceiptOutcome")
        require_utc(self.finished_at, "Receipt.finished_at")


@dataclass(frozen=True, slots=True, kw_only=True)
class ClaimResult:
    """Outcome of a claim attempt: `claim` is set exactly when the caller won.

    `replayed` is True when the win is an idempotent replay of an earlier claim
    (same key, same seat, still live) rather than newly acquired execution rights.
    """

    claim: Claim | None
    reason: str
    replayed: bool = False

    @property
    def won(self) -> bool:
        return self.claim is not None


class ReceiptRejected(ValueError):
    """A receipt did not come from a claim its holder actually made."""


class WorkStore(Protocol):
    """Storage contract for work items, claims and receipts.

    Rules every implementation must uphold (the contract kit checks them):
    concurrent claims on one item produce exactly one winner; a live lease blocks
    other seats and an expired one can be reclaimed; only the holder releases;
    an item with a SUCCEEDED receipt cannot be claimed again; a receipt needs a
    claim made by its holder; receipts and submissions are idempotent by key.
    A claim blocks every other seat until it is released, completed or its lease
    expires, whatever `now` each caller passes (clocks are not synchronised).
    Replaying a claim's key returns that claim only while it is still the live
    claim of an uncompleted item (flagged `replayed`); after that the key is spent.
    """

    def submit(self, item: WorkItem) -> bool:
        """Store the item; False if its idempotency key was already submitted."""

    def claim(
        self, work_item_id: str, holder: Seat, *, now: datetime, lease: timedelta, idempotency_key: str
    ) -> ClaimResult: ...

    def release(self, work_item_id: str, holder: Seat, *, now: datetime) -> bool:
        """Release the live claim; False unless `holder` holds it."""

    def current_claim(self, work_item_id: str, *, now: datetime) -> Claim | None: ...

    def record_receipt(self, receipt: Receipt) -> bool:
        """Record the receipt; False if its idempotency key was already recorded."""

    def receipts(self, work_item_id: str) -> Sequence[Receipt]: ...


class InMemoryWorkStore:
    """Reference `WorkStore`: thread-safe, process-local."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, WorkItem] = {}
        self._item_keys: set[str] = set()
        self._claims: dict[str, Claim] = {}
        self._claim_keys: dict[str, Claim] = {}
        self._current: dict[str, str] = {}  # work item id -> live-candidate claim id
        self._receipts: dict[str, Receipt] = {}  # idempotency key -> receipt

    def submit(self, item: WorkItem) -> bool:
        with self._lock:
            if item.idempotency_key in self._item_keys:
                return False
            self._item_keys.add(item.idempotency_key)
            self._items[item.id] = item
            return True

    def claim(
        self, work_item_id: str, holder: Seat, *, now: datetime, lease: timedelta, idempotency_key: str
    ) -> ClaimResult:
        require_utc(now, "now")
        require_text(idempotency_key, "idempotency_key")
        if lease <= timedelta(0):
            raise ValueError("lease must be positive")
        with self._lock:
            if work_item_id not in self._items:
                return ClaimResult(claim=None, reason="unknown work item")
            if any(
                r.work_item_id == work_item_id and r.outcome is ReceiptOutcome.SUCCEEDED
                for r in self._receipts.values()
            ):
                return ClaimResult(claim=None, reason="work item already completed")
            previous = self._claim_keys.get(idempotency_key)
            if previous is not None:
                if previous.work_item_id != work_item_id or previous.holder.id != holder.id:
                    return ClaimResult(claim=None, reason="idempotency key belongs to another claim")
                if self._live_claim(work_item_id, now) != previous:
                    return ClaimResult(claim=None, reason="claim is no longer live; use a new idempotency key")
                return ClaimResult(claim=previous, reason="replayed", replayed=True)
            current = self._live_claim(work_item_id, now)
            if current is not None:
                return ClaimResult(claim=None, reason=f"held by seat {current.holder.id}")
            claim = Claim(
                id=uuid.uuid4().hex,
                work_item_id=work_item_id,
                holder=holder,
                leased_at=now,
                expires_at=now + lease,
                idempotency_key=idempotency_key,
            )
            self._claims[claim.id] = claim
            self._claim_keys[idempotency_key] = claim
            self._current[work_item_id] = claim.id
            return ClaimResult(claim=claim, reason="claimed")

    def release(self, work_item_id: str, holder: Seat, *, now: datetime) -> bool:
        require_utc(now, "now")
        with self._lock:
            current = self._live_claim(work_item_id, now)
            if current is None or current.holder.id != holder.id:
                return False
            del self._current[work_item_id]
            return True

    def current_claim(self, work_item_id: str, *, now: datetime) -> Claim | None:
        require_utc(now, "now")
        with self._lock:
            return self._live_claim(work_item_id, now)

    def record_receipt(self, receipt: Receipt) -> bool:
        with self._lock:
            if receipt.idempotency_key in self._receipts:
                return False
            claim = self._claims.get(receipt.claim_id)
            if (
                claim is None
                or claim.work_item_id != receipt.work_item_id
                or claim.holder.id != receipt.holder_seat_id
            ):
                raise ReceiptRejected("receipt does not match a claim made by its holder")
            self._receipts[receipt.idempotency_key] = receipt
            return True

    def receipts(self, work_item_id: str) -> Sequence[Receipt]:
        with self._lock:
            return tuple(r for r in self._receipts.values() if r.work_item_id == work_item_id)

    def _live_claim(self, work_item_id: str, now: datetime) -> Claim | None:
        claim_id = self._current.get(work_item_id)
        claim = self._claims.get(claim_id) if claim_id else None
        return claim if claim is not None and claim.is_live(now) else None

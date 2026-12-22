"""Contract checks for `WorkStore` implementations (claims, leases, receipts).

Each check takes a zero-argument factory returning a fresh, empty `WorkStore`.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from typing import Callable

from ..executor import InMemoryExecutor, run_claimed
from ..work import ClaimResult, Receipt, ReceiptOutcome, ReceiptRejected, WorkStore
from ._fixtures import HOUR, T0, check, seat, work_item

WorkStoreFactory = Callable[[], WorkStore]


def _receipt(claim, key: str = "r-key", outcome=ReceiptOutcome.SUCCEEDED) -> Receipt:
    return Receipt(
        id=f"r-{key}",
        work_item_id=claim.work_item_id,
        claim_id=claim.id,
        holder_seat_id=claim.holder.id,
        outcome=outcome,
        finished_at=T0,
        idempotency_key=key,
    )


def check_submit_is_idempotent(factory: WorkStoreFactory) -> None:
    store = factory()
    check(store.submit(work_item()) is True, "first submit must be stored")
    check(store.submit(work_item()) is False, "same idempotency key must not store a second item")


def check_unknown_work_item_cannot_be_claimed(factory: WorkStoreFactory) -> None:
    result = factory().claim("nope", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    check(not result.won, "a claim on an unknown work item must lose")


def check_concurrent_claim_wins_once(factory: WorkStoreFactory) -> None:
    contenders = 16
    for attempt in range(10):
        store = factory()
        store.submit(work_item())
        barrier = threading.Barrier(contenders)
        results: list[ClaimResult] = []
        errors: list[BaseException] = []
        guard = threading.Lock()

        def contend(n: int) -> None:
            try:
                barrier.wait(timeout=10)
                outcome = store.claim(
                    "w1", seat(f"s{n}"), now=T0, lease=HOUR, idempotency_key=f"claim-{attempt}-{n}"
                )
                with guard:
                    results.append(outcome)
            except BaseException as exc:  # surfaced below, in the calling thread
                with guard:
                    errors.append(exc)

        threads = [threading.Thread(target=contend, args=(n,)) for n in range(contenders)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        check(not errors, f"claim raised in a worker thread: {errors[:1]}")
        check(len(results) == contenders, "every contender must get an answer")
        winners = [r for r in results if r.won]
        check(len(winners) == 1, f"exactly one concurrent claim must win, got {len(winners)}")
        held = store.current_claim("w1", now=T0)
        check(held is not None and held.id == winners[0].claim.id, "the winner must be the current claim")


def check_same_idempotency_key_replays_the_claim(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item())
    first = store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    again = store.claim("w1", seat("s1"), now=T0 + timedelta(minutes=1), lease=HOUR, idempotency_key="k1")
    check(first.won and again.won, "a replayed claim must still win")
    check(first.claim.id == again.claim.id, "a replayed claim must return the same claim, not a new one")
    stolen = store.claim("w1", seat("s2"), now=T0, lease=HOUR, idempotency_key="k1")
    check(not stolen.won, "another seat cannot reuse a claim's idempotency key")


def check_spent_idempotency_key_cannot_replay(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item("w1"))
    store.submit(work_item("w2"))
    store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    expired = store.claim("w1", seat("s1"), now=T0 + HOUR, lease=HOUR, idempotency_key="k1")
    check(not expired.won, "replaying a key after its lease expired must not hand back the dead claim")
    check(store.claim("w1", seat("s2"), now=T0 + HOUR, lease=HOUR, idempotency_key="k2").won,
          "another seat takes the item once the lease has expired")
    check(not store.claim("w1", seat("s1"), now=T0 + HOUR, lease=HOUR, idempotency_key="k1").won,
          "a superseded claim cannot be replayed while another seat holds the item")
    done = store.claim("w2", seat("s1"), now=T0, lease=HOUR, idempotency_key="k3").claim
    store.record_receipt(_receipt(done))
    check(not store.claim("w2", seat("s1"), now=T0, lease=HOUR, idempotency_key="k3").won,
          "replaying the claim of a completed item must not win")


def check_replayed_claim_is_flagged(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item())
    first = store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    again = store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    check(not first.replayed and again.replayed, "only the second attempt is a replay")


def check_retry_never_executes_twice(factory: WorkStoreFactory) -> None:
    store = factory()
    item = work_item()
    store.submit(item)
    executor = InMemoryExecutor()
    first = run_claimed(store, executor, item, seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    retry = run_claimed(store, executor, item, seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    check(first is not None and retry is None, "a retry with the same key must not run the work again")
    check(executor.calls == 1, "the work executed exactly once")
    # also when the first run is still in progress: replay of a live, uncompleted claim
    store2 = factory()
    store2.submit(item)
    store2.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    again = InMemoryExecutor()
    check(run_claimed(store2, again, item, seat("s1"), now=T0, lease=HOUR, idempotency_key="k1") is None
          and again.calls == 0, "a retry while the first attempt may still be running must not execute")


def check_out_of_order_clocks_cannot_double_win(factory: WorkStoreFactory) -> None:
    skew = timedelta(milliseconds=5)
    store = factory()
    store.submit(work_item())
    check(store.claim("w1", seat("s1"), now=T0 + skew, lease=HOUR, idempotency_key="k1").won, "first claim wins")
    behind = store.claim("w1", seat("s2"), now=T0, lease=HOUR, idempotency_key="k2")
    check(not behind.won, "a caller whose clock is behind the holder's must not win a held item")
    ahead = store.claim("w1", seat("s3"), now=T0 + 2 * skew, lease=HOUR, idempotency_key="k3")
    check(not ahead.won, "a caller whose clock is ahead must not win a held item either")
    held = store.current_claim("w1", now=T0)
    check(held is not None and held.holder.id == "s1", "a clock behind the claim still sees it as held")
    check(store.release("w1", seat("s1"), now=T0) is True, "the holder can release with a clock behind its own claim")
    check(store.release("w1", seat("s2"), now=T0 - skew) is False, "a non-holder still cannot release")


def check_out_of_order_clocks_never_run_twice(factory: WorkStoreFactory) -> None:
    store = factory()
    item = work_item()
    store.submit(item)
    second = InMemoryExecutor()
    overlapping: list = []

    def while_first_is_running(_item, _claim) -> str:
        # the second seat's clock is behind the first claim; the first run is still in progress
        overlapping.append(run_claimed(store, second, item, seat("s2"), now=T0, lease=HOUR, idempotency_key="k2"))
        return ""

    first = InMemoryExecutor(handler=while_first_is_running)
    ran = run_claimed(store, first, item, seat("s1"), now=T0 + timedelta(milliseconds=5), lease=HOUR,
                      idempotency_key="k1")
    check(ran is not None and overlapping == [None], "a seat with a lagging clock must not run an item in progress")
    check(first.calls == 1 and second.calls == 0, "the work executed exactly once")
    check(len(store.receipts("w1")) == 1, "exactly one receipt was stored")


def check_concurrent_claims_with_skewed_clocks_win_once(factory: WorkStoreFactory) -> None:
    contenders = 16
    for attempt in range(10):
        store = factory()
        store.submit(work_item())
        barrier = threading.Barrier(contenders)
        results: list[ClaimResult] = []
        errors: list[BaseException] = []
        guard = threading.Lock()

        def contend(n: int) -> None:
            try:
                barrier.wait(timeout=10)
                # every contender's clock reads a different instant, in no particular arrival order
                outcome = store.claim("w1", seat(f"s{n}"), now=T0 + timedelta(milliseconds=n), lease=HOUR,
                                      idempotency_key=f"claim-{attempt}-{n}")
                with guard:
                    results.append(outcome)
            except BaseException as exc:
                with guard:
                    errors.append(exc)

        threads = [threading.Thread(target=contend, args=(n,)) for n in range(contenders)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        check(not errors, f"claim raised in a worker thread: {errors[:1]}")
        winners = [r for r in results if r.won]
        check(len(results) == contenders and len(winners) == 1,
              f"exactly one claim may win when contenders' clocks disagree, got {len(winners)}")


def check_live_lease_blocks_other_seats(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item())
    check(store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1").won, "first claim wins")
    late = store.claim("w1", seat("s2"), now=T0 + timedelta(minutes=59), lease=HOUR, idempotency_key="k2")
    check(not late.won, "a live lease must block other seats")


def check_expired_lease_can_be_reclaimed(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item())
    store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    after = T0 + HOUR
    check(store.current_claim("w1", now=after) is None, "an expired lease is no longer the current claim")
    taken = store.claim("w1", seat("s2"), now=after, lease=HOUR, idempotency_key="k2")
    check(taken.won and taken.claim.holder.id == "s2", "an expired lease must be reclaimable by another seat")


def check_only_the_holder_can_release(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item())
    store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    check(store.release("w1", seat("s2"), now=T0) is False, "a non-holder must not release the claim")
    held = store.current_claim("w1", now=T0)
    check(held is not None and held.holder.id == "s1", "the claim must survive a foreign release attempt")
    check(store.release("w1", seat("s1"), now=T0) is True, "the holder can release its own claim")
    check(store.current_claim("w1", now=T0) is None, "a released claim is no longer current")
    check(store.claim("w1", seat("s2"), now=T0, lease=HOUR, idempotency_key="k2").won, "released item is claimable")


def check_duplicate_receipt_recorded_once(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item())
    claim = store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1").claim
    check(store.record_receipt(_receipt(claim)) is True, "first receipt must be recorded")
    check(store.record_receipt(_receipt(claim)) is False, "a duplicate receipt must not be recorded again")
    check(len(store.receipts("w1")) == 1, "a duplicate receipt must be counted once")


def check_concurrent_duplicate_receipts_recorded_once(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item())
    claim = store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1").claim
    barrier = threading.Barrier(8)
    outcomes: list[bool] = []
    guard = threading.Lock()

    def send() -> None:
        barrier.wait(timeout=10)
        recorded = store.record_receipt(_receipt(claim))
        with guard:
            outcomes.append(recorded)

    threads = [threading.Thread(target=send) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    check(outcomes.count(True) == 1, "exactly one concurrent duplicate receipt may be recorded")
    check(len(store.receipts("w1")) == 1, "concurrent duplicate receipts must be counted once")


def check_receipt_needs_the_holders_claim(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item())
    claim = store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1").claim
    forged = Receipt(
        id="r-x", work_item_id="w1", claim_id=claim.id, holder_seat_id="s2",
        outcome=ReceiptOutcome.SUCCEEDED, finished_at=T0, idempotency_key="r-forged",
    )
    unclaimed = Receipt(
        id="r-y", work_item_id="w1", claim_id="never-claimed", holder_seat_id="s1",
        outcome=ReceiptOutcome.SUCCEEDED, finished_at=T0, idempotency_key="r-unclaimed",
    )
    for bad in (forged, unclaimed):
        try:
            store.record_receipt(bad)
        except ReceiptRejected:
            continue
        raise AssertionError("a receipt without the holder's claim must be rejected")
    check(len(store.receipts("w1")) == 0, "a rejected receipt must not be stored")


def check_completed_item_cannot_be_claimed_again(factory: WorkStoreFactory) -> None:
    store = factory()
    store.submit(work_item("w1"))
    store.submit(work_item("w2"))
    done = store.claim("w1", seat("s1"), now=T0, lease=HOUR, idempotency_key="k1").claim
    store.record_receipt(_receipt(done))
    check(not store.claim("w1", seat("s2"), now=T0 + 2 * HOUR, lease=HOUR, idempotency_key="k2").won,
          "an item with a SUCCEEDED receipt must not be claimable again")
    failed = store.claim("w2", seat("s1"), now=T0, lease=HOUR, idempotency_key="k3").claim
    store.record_receipt(_receipt(failed, key="r-fail", outcome=ReceiptOutcome.FAILED))
    store.release("w2", seat("s1"), now=T0)
    check(store.claim("w2", seat("s2"), now=T0, lease=HOUR, idempotency_key="k4").won,
          "an item whose run FAILED must be claimable again")


def check_loser_never_executes(factory: WorkStoreFactory) -> None:
    store = factory()
    item = work_item()
    store.submit(item)
    winner_exec, loser_exec = InMemoryExecutor(), InMemoryExecutor()
    receipt = run_claimed(store, winner_exec, item, seat("s1"), now=T0, lease=HOUR, idempotency_key="k1")
    skipped = run_claimed(store, loser_exec, item, seat("s2"), now=T0, lease=HOUR, idempotency_key="k2")
    check(receipt is not None and winner_exec.calls == 1, "the winner executes once")
    check(skipped is None and loser_exec.calls == 0, "a seat that lost the claim must never execute")
    check(len(store.receipts("w1")) == 1, "the winner's receipt is recorded")


WORK_STORE_CHECKS: dict[str, Callable[[WorkStoreFactory], None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (
        check_submit_is_idempotent,
        check_unknown_work_item_cannot_be_claimed,
        check_concurrent_claim_wins_once,
        check_same_idempotency_key_replays_the_claim,
        check_spent_idempotency_key_cannot_replay,
        check_replayed_claim_is_flagged,
        check_retry_never_executes_twice,
        check_live_lease_blocks_other_seats,
        check_out_of_order_clocks_cannot_double_win,
        check_out_of_order_clocks_never_run_twice,
        check_concurrent_claims_with_skewed_clocks_win_once,
        check_expired_lease_can_be_reclaimed,
        check_only_the_holder_can_release,
        check_duplicate_receipt_recorded_once,
        check_concurrent_duplicate_receipts_recorded_once,
        check_receipt_needs_the_holders_claim,
        check_completed_item_cannot_be_claimed_again,
        check_loser_never_executes,
    )
}

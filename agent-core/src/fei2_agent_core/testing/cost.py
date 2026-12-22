"""Contract checks for `CostSink` implementations.

Each check takes a zero-argument factory returning a fresh, empty `CostSink`.
"""

from __future__ import annotations

import threading
from decimal import Decimal
from typing import Callable

from ..cost import CostEvent, CostSink
from ._fixtures import T0, check

CostSinkFactory = Callable[[], CostSink]


def _event(key: str, *, amount: str = "0.25", work_item_id: str | None = "w1", seat_id: str | None = "s1") -> CostEvent:
    return CostEvent(
        id=f"c-{key}", provider="acme-llm", unit="tokens", units=Decimal("1000"), amount=Decimal(amount),
        currency="USD", occurred_at=T0, idempotency_key=key, work_item_id=work_item_id, seat_id=seat_id,
    )


def check_duplicate_cost_recorded_once(factory: CostSinkFactory) -> None:
    sink = factory()
    check(sink.record(_event("k1")) is True, "first cost event must be recorded")
    check(sink.record(_event("k1")) is False, "a duplicate cost event must not be recorded again")
    check(sink.record(_event("k1", amount="99")) is False, "a replay with different numbers is still a duplicate")
    events = sink.events()
    check(len(events) == 1 and events[0].amount == Decimal("0.25"), "the first event wins and is counted once")


def check_concurrent_duplicate_costs_recorded_once(factory: CostSinkFactory) -> None:
    sink = factory()
    barrier = threading.Barrier(8)
    outcomes: list[bool] = []
    guard = threading.Lock()

    def send() -> None:
        barrier.wait(timeout=10)
        recorded = sink.record(_event("k1"))
        with guard:
            outcomes.append(recorded)

    threads = [threading.Thread(target=send) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    check(outcomes.count(True) == 1, "exactly one concurrent duplicate may be recorded")
    check(len(sink.events()) == 1, "concurrent duplicates must be counted once")


def check_distinct_costs_are_all_recorded(factory: CostSinkFactory) -> None:
    sink = factory()
    sink.record(_event("k1"))
    sink.record(_event("k2", work_item_id=None))
    sink.record(_event("k3", seat_id=None))
    events = sink.events()
    check({e.idempotency_key for e in events} == {"k1", "k2", "k3"}, "events with distinct keys are all kept")
    check(sum(e.amount for e in events) == Decimal("0.75"), "recorded amounts add up exactly")
    check({(e.work_item_id, e.seat_id) for e in events} == {("w1", "s1"), (None, "s1"), ("w1", None)},
          "attribution is stored as given")


COST_SINK_CHECKS: dict[str, Callable[[CostSinkFactory], None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (
        check_duplicate_cost_recorded_once,
        check_concurrent_duplicate_costs_recorded_once,
        check_distinct_costs_are_all_recorded,
    )
}

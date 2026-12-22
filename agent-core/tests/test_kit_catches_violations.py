"""The kit must fail broken implementations; a kit that cannot fail proves nothing."""

import time
import uuid

import pytest

from fei2_agent_core import (
    Claim,
    ClaimResult,
    CostEvent,
    InMemoryCostSink,
    InMemoryMemoryStore,
    InMemoryWorkStore,
    MemoryRecord,
)
from fei2_agent_core.testing import (
    COST_SINK_CHECKS,
    GRANT_CHECKS,
    MEMORY_STORE_CHECKS,
    METRIC_CHECKS,
    WORK_STORE_CHECKS,
)
from fei2_agent_core.evidence import MetricPolicy, MetricResult, MetricStatus
from fei2_agent_core.policy import PolicyDecision


class RacyWorkStore(InMemoryWorkStore):
    """Checks for a live claim, then claims, without holding the lock across both."""

    def claim(self, work_item_id, holder, *, now, lease, idempotency_key):
        if self.current_claim(work_item_id, now=now) is not None:
            return ClaimResult(claim=None, reason="held")
        time.sleep(0.001)  # widen the check-then-act window
        claim = Claim(id=uuid.uuid4().hex, work_item_id=work_item_id, holder=holder, leased_at=now,
                      expires_at=now + lease, idempotency_key=idempotency_key)
        with self._lock:
            self._claims[claim.id] = claim
            self._current[work_item_id] = claim.id
        return ClaimResult(claim=claim, reason="claimed")


class DoubleCountingReceipts(InMemoryWorkStore):
    def record_receipt(self, receipt):
        super().record_receipt(receipt)
        return True


class IgnoresExpiry(InMemoryWorkStore):
    def _live_claim(self, work_item_id, now):
        claim_id = self._current.get(work_item_id)
        return self._claims.get(claim_id) if claim_id else None


class ReplaysSpentClaims(InMemoryWorkStore):
    """Hands back the original claim for a known key without checking it is still live."""

    def claim(self, work_item_id, holder, *, now, lease, idempotency_key):
        previous = self._claim_keys.get(idempotency_key)
        if previous is not None:
            return ClaimResult(claim=previous, reason="replayed")
        return super().claim(work_item_id, holder, now=now, lease=lease, idempotency_key=idempotency_key)


class LeakyMemory(InMemoryMemoryStore):
    def recall(self, *, scopes, reader_id, text="", limit=20):
        return tuple(self._records.values())


class DuplicateCosts(InMemoryCostSink):
    def record(self, event: CostEvent) -> bool:
        self._events[event.id] = event
        return True


def _fails(check, *args):
    with pytest.raises(AssertionError):
        check(*args)


def test_racy_claim_is_caught_by_real_threads():
    _fails(WORK_STORE_CHECKS["concurrent_claim_wins_once"], RacyWorkStore)


def test_duplicate_receipts_are_caught():
    _fails(WORK_STORE_CHECKS["duplicate_receipt_recorded_once"], DoubleCountingReceipts)


def test_leases_that_never_expire_are_caught():
    _fails(WORK_STORE_CHECKS["expired_lease_can_be_reclaimed"], IgnoresExpiry)


def test_replaying_a_spent_claim_is_caught():
    _fails(WORK_STORE_CHECKS["spent_idempotency_key_cannot_replay"], ReplaysSpentClaims)
    _fails(WORK_STORE_CHECKS["retry_never_executes_twice"], ReplaysSpentClaims)


def test_scope_leak_is_caught():
    _fails(MEMORY_STORE_CHECKS["out_of_scope_memory_is_never_returned"], LeakyMemory)


def test_duplicate_costs_are_caught():
    _fails(COST_SINK_CHECKS["duplicate_cost_recorded_once"], DuplicateCosts)


def test_grant_rules_catch_a_rule_that_ignores_expiry():
    def always_allow(grants, **request):
        return PolicyDecision(allowed=True, reason="yes", grant_id="g")

    _fails(GRANT_CHECKS["expired_grant_is_refused"], always_allow)
    _fails(GRANT_CHECKS["changed_request_is_not_covered"], always_allow)


def test_metric_rules_catch_an_empty_pass():
    def optimistic(policy: MetricPolicy, events) -> MetricResult:
        return MetricResult(status=MetricStatus.PASS, numerator=0, denominator=0, sample_size=0,
                            hard_failures=0, reason="fine")

    _fails(METRIC_CHECKS["zero_samples_is_unknown_never_a_pass"], optimistic)

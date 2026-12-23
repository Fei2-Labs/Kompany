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
    Visibility,
)
from fei2_agent_core.testing import (
    COST_SINK_CHECKS,
    GRANT_CHECKS,
    ORIGIN_CHECKS,
    MEMORY_STORE_CHECKS,
    METRIC_CHECKS,
    WORK_STORE_CHECKS,
)
from fei2_agent_core.evidence import MetricPolicy, MetricResult, MetricStatus
from fei2_agent_core.approval import decide_approval
from fei2_agent_core.policy import PolicyDecision, decide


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


class TrustsCallerClock(InMemoryWorkStore):
    """Treats a claim as dead when the caller's `now` is before it was made (the reported bug)."""

    def _live_claim(self, work_item_id, now):
        claim_id = self._current.get(work_item_id)
        claim = self._claims.get(claim_id) if claim_id else None
        return claim if claim is not None and claim.leased_at <= now < claim.expires_at else None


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


class LeaksPrivateAcrossScopes(InMemoryMemoryStore):
    """(in scope and SHARED) or (PRIVATE and author is the reader): ignores scope for private records."""

    def recall(self, *, scopes, reader_id, text="", limit=20):
        found = [
            r for r in self._records.values()
            if ((r.scope in scopes and r.visibility is Visibility.SHARED)
                or (r.visibility is Visibility.PRIVATE and r.provenance.author_id == reader_id))
            and text.lower() in r.content.lower()
        ]
        found.sort(key=lambda r: (r.provenance.recorded_at, r.id), reverse=True)
        return tuple(found[:limit])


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


@pytest.mark.parametrize(
    "name",
    [
        "out_of_order_clocks_cannot_double_win",
        "out_of_order_clocks_never_run_twice",
        "concurrent_claims_with_skewed_clocks_win_once",
    ],
)
def test_a_store_that_trusts_the_callers_clock_is_caught(name):
    _fails(WORK_STORE_CHECKS[name], TrustsCallerClock)


def test_replaying_a_spent_claim_is_caught():
    _fails(WORK_STORE_CHECKS["spent_idempotency_key_cannot_replay"], ReplaysSpentClaims)
    _fails(WORK_STORE_CHECKS["retry_never_executes_twice"], ReplaysSpentClaims)


def test_scope_leak_is_caught():
    _fails(MEMORY_STORE_CHECKS["out_of_scope_memory_is_never_returned"], LeakyMemory)


def test_private_memory_scope_leak_is_caught():
    _fails(MEMORY_STORE_CHECKS["private_memory_never_leaks_across_scopes"], LeaksPrivateAcrossScopes)


def test_duplicate_costs_are_caught():
    _fails(COST_SINK_CHECKS["duplicate_cost_recorded_once"], DuplicateCosts)


def test_grant_rules_catch_a_rule_that_ignores_expiry():
    def always_allow(grants, **request):
        return PolicyDecision(allowed=True, reason="yes", grant_id="g")

    _fails(GRANT_CHECKS["expired_grant_is_refused"], always_allow)
    _fails(GRANT_CHECKS["changed_request_is_not_covered"], always_allow)


def test_approval_rules_catch_a_paid_gate_that_a_threshold_can_override():
    from fei2_agent_core.testing import APPROVAL_CHECKS

    def lets_paid_through(tier, *, paid=False, **rest):
        return decide_approval(tier, **rest)

    def ignores_cost(tier, *, estimated_cost, thresholds, paid=False):
        return decide_approval(tier, estimated_cost=0, thresholds=thresholds, paid=paid)

    def allows_everything(tier, **rest):
        return PolicyDecision(allowed=True, reason="yes")

    _fails(APPROVAL_CHECKS["paid_action_never_runs_without_approval"], lets_paid_through)
    _fails(APPROVAL_CHECKS["cost_above_the_tier_limit_needs_approval"], ignores_cost)
    _fails(APPROVAL_CHECKS["approve_before_always_needs_approval"], allows_everything)
    _fails(APPROVAL_CHECKS["unknown_tier_fails_closed"], allows_everything)


def test_tool_context_checks_catch_a_context_missing_a_seam():
    from fei2_agent_core.testing import TOOL_CONTEXT_CHECKS

    class Bare:
        def __init__(self, run_id):
            self.run_id = run_id

    _fails(TOOL_CONTEXT_CHECKS["context_satisfies_the_core_protocol"], Bare)


def test_owner_rules_catch_cross_workspace_approval():
    from fei2_agent_core import origin as origin_module

    def any_owner(origin, *, workspace_owner_of, **fields):
        # the reported bug: any direct OWNER message approves any scope
        return origin_module.owner_grant_from_origin(origin, workspace_owner_of=lambda scope: origin.author.id, **fields)

    _fails(ORIGIN_CHECKS["owner_approval_is_bound_to_the_workspace"], any_owner)

    def ignores_ownership_change(grants, *, workspace_owner_of=None, **request):
        return decide(grants, **request)

    _fails(GRANT_CHECKS["owner_grant_dies_when_ownership_changes"], ignores_ownership_change)


def test_metric_rules_catch_an_empty_pass():
    def optimistic(policy: MetricPolicy, events) -> MetricResult:
        return MetricResult(status=MetricStatus.PASS, numerator=0, denominator=0, sample_size=0,
                            hard_failures=0, reason="fine")

    _fails(METRIC_CHECKS["zero_samples_is_unknown_never_a_pass"], optimistic)

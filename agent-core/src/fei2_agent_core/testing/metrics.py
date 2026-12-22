"""Contract checks for metric evaluation from evidence.

Each check takes the evaluator under test — `(MetricPolicy, events) -> MetricResult` —
and defaults to the reference `MetricPolicy.evaluate`.
"""

from __future__ import annotations

from typing import Callable, Iterable

from ..evidence import EvidenceEvent, EvidenceOutcome, MetricPolicy, MetricResult, MetricStatus
from ._fixtures import T0, check

Evaluate = Callable[[MetricPolicy, Iterable[EvidenceEvent]], MetricResult]


def _reference(policy: MetricPolicy, events: Iterable[EvidenceEvent]) -> MetricResult:
    return policy.evaluate(events)


def _event(n: int, outcome: EvidenceOutcome, *, kind: str = "review", key: str | None = None,
           subject: str = "agent-1") -> EvidenceEvent:
    return EvidenceEvent(
        id=f"e{n}", kind=kind, subject_id=subject, actor_id="reviewer", outcome=outcome,
        occurred_at=T0, idempotency_key=key or f"e-key-{n}",
    )


def _policy(**overrides) -> MetricPolicy:
    fields = dict(name="review pass rate", event_kind="review", pass_ratio=0.8, min_samples=3)
    fields.update(overrides)
    return MetricPolicy(**fields)


def check_zero_samples_is_unknown_never_a_pass(evaluate: Evaluate = _reference) -> None:
    for policy in (_policy(), _policy(min_samples=1, pass_ratio=0.0)):
        result = evaluate(policy, [])
        check(result.status is MetricStatus.UNKNOWN, "no evidence must be reported as unknown, not a pass")
        check((result.numerator, result.denominator, result.sample_size, result.hard_failures) == (0, 0, 0, 0),
              "an empty result reports zero counts")
    unrelated = [_event(n, EvidenceOutcome.PASS, kind="other") for n in range(5)]
    check(evaluate(_policy(), unrelated).status is MetricStatus.UNKNOWN, "events of another kind are not samples")


def check_too_few_samples_is_unknown(evaluate: Evaluate = _reference) -> None:
    result = evaluate(_policy(min_samples=3), [_event(n, EvidenceOutcome.PASS) for n in range(2)])
    check(result.status is MetricStatus.UNKNOWN, "fewer judged samples than the minimum must be unknown")
    check(result.sample_size == 2 and result.denominator == 2, "the sample counts are still reported")


def check_reports_numerator_denominator_and_sample_size(evaluate: Evaluate = _reference) -> None:
    events = [_event(n, EvidenceOutcome.PASS) for n in range(4)]
    events += [_event(4, EvidenceOutcome.FAIL), _event(5, EvidenceOutcome.INCONCLUSIVE)]
    result = evaluate(_policy(pass_ratio=0.8), events)
    check((result.numerator, result.denominator, result.sample_size) == (4, 5, 6),
          "inconclusive events count as samples but not in the denominator")
    check(result.status is MetricStatus.PASS and result.hard_failures == 0, "4/5 meets an 80% bar")
    below = evaluate(_policy(pass_ratio=0.9), events)
    check(below.status is MetricStatus.FAIL, "4/5 misses a 90% bar")


def check_hard_failure_fails_regardless_of_ratio(evaluate: Evaluate = _reference) -> None:
    events = [_event(n, EvidenceOutcome.PASS) for n in range(20)] + [_event(99, EvidenceOutcome.HARD_FAIL)]
    result = evaluate(_policy(pass_ratio=0.5), events)
    check(result.status is MetricStatus.FAIL and result.hard_failures == 1,
          "a hard failure must fail the metric however many passes surround it")
    alone = evaluate(_policy(min_samples=5), [_event(1, EvidenceOutcome.HARD_FAIL)])
    check(alone.status is MetricStatus.FAIL, "a hard failure is not hidden by the minimum sample size")


def check_duplicate_events_count_once(evaluate: Evaluate = _reference) -> None:
    events = [_event(n, EvidenceOutcome.PASS, key="same-key") for n in range(10)]
    result = evaluate(_policy(min_samples=2), events)
    check(result.sample_size == 1, "events sharing an idempotency key are one sample")
    check(result.status is MetricStatus.UNKNOWN, "repeats cannot manufacture a sample size")


def check_subject_filter(evaluate: Evaluate = _reference) -> None:
    events = [_event(n, EvidenceOutcome.PASS, subject="a1") for n in range(3)]
    events += [_event(10 + n, EvidenceOutcome.FAIL, subject="a2") for n in range(3)]
    result = evaluate(_policy(subject_id="a1"), events)
    check(result.status is MetricStatus.PASS and result.sample_size == 3, "only the named subject's events count")


METRIC_CHECKS: dict[str, Callable[..., None]] = {
    fn.__name__.removeprefix("check_"): fn
    for fn in (
        check_zero_samples_is_unknown_never_a_pass,
        check_too_few_samples_is_unknown,
        check_reports_numerator_denominator_and_sample_size,
        check_hard_failure_fails_regardless_of_ratio,
        check_duplicate_events_count_once,
        check_subject_filter,
    )
}

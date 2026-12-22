"""EvidenceEvent and MetricPolicy: metrics computed from evidence, unknown when untested."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Iterable

from ._validation import require_text, require_utc


class EvidenceOutcome(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    HARD_FAIL = "hard_fail"  # a failure that no pass rate can offset
    INCONCLUSIVE = "inconclusive"  # observed but not judged; not part of the denominator


@dataclass(frozen=True, slots=True, kw_only=True)
class EvidenceEvent:
    """One accountable observation: who did what, to what, with what result.

    Invariant: carries an idempotency key; a repeated event counts once.
    """

    id: str
    kind: str
    subject_id: str
    actor_id: str
    outcome: EvidenceOutcome
    occurred_at: datetime
    idempotency_key: str
    detail: str = ""

    def __post_init__(self) -> None:
        for name in ("id", "kind", "subject_id", "actor_id", "idempotency_key"):
            require_text(getattr(self, name), f"EvidenceEvent.{name}")
        if not isinstance(self.outcome, EvidenceOutcome):
            raise ValueError("EvidenceEvent.outcome must be an EvidenceOutcome")
        require_utc(self.occurred_at, "EvidenceEvent.occurred_at")


class MetricStatus(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    UNKNOWN = "unknown"  # not enough evidence; never a pass


@dataclass(frozen=True, slots=True, kw_only=True)
class MetricResult:
    """A computed metric, with the numbers behind the verdict.

    `sample_size` counts distinct matching events; `denominator` those with a
    judged outcome (everything but INCONCLUSIVE); `numerator` the passes.
    """

    status: MetricStatus
    numerator: int
    denominator: int
    sample_size: int
    hard_failures: int
    reason: str


@dataclass(frozen=True, slots=True, kw_only=True)
class MetricPolicy:
    """Rule for turning evidence into a verdict.

    Invariant: only events of `event_kind` count (and only for `subject_id` if
    set), each idempotency key once. The result is UNKNOWN until `min_samples`
    judged events exist — zero samples is never a pass. Any hard failure is a
    FAIL; otherwise PASS needs numerator/denominator >= `pass_ratio`.
    """

    name: str
    event_kind: str
    pass_ratio: float
    min_samples: int = 1
    subject_id: str | None = None

    def __post_init__(self) -> None:
        require_text(self.name, "MetricPolicy.name")
        require_text(self.event_kind, "MetricPolicy.event_kind")
        if not 0 <= self.pass_ratio <= 1:
            raise ValueError("MetricPolicy.pass_ratio must be between 0 and 1")
        if self.min_samples < 1:
            raise ValueError("MetricPolicy.min_samples must be at least 1")

    def evaluate(self, events: Iterable[EvidenceEvent]) -> MetricResult:
        seen: dict[str, EvidenceEvent] = {}
        for event in events:
            if event.kind != self.event_kind:
                continue
            if self.subject_id is not None and event.subject_id != self.subject_id:
                continue
            seen.setdefault(event.idempotency_key, event)
        outcomes = [e.outcome for e in seen.values()]
        passes = outcomes.count(EvidenceOutcome.PASS)
        hard = outcomes.count(EvidenceOutcome.HARD_FAIL)
        judged = len(outcomes) - outcomes.count(EvidenceOutcome.INCONCLUSIVE)

        def result(status: MetricStatus, reason: str) -> MetricResult:
            return MetricResult(
                status=status,
                numerator=passes,
                denominator=judged,
                sample_size=len(outcomes),
                hard_failures=hard,
                reason=reason,
            )

        if hard:
            return result(MetricStatus.FAIL, f"{hard} hard failure(s)")
        if judged < self.min_samples:
            return result(MetricStatus.UNKNOWN, f"{judged} judged sample(s), need {self.min_samples}")
        if passes / judged >= self.pass_ratio:
            return result(MetricStatus.PASS, f"{passes}/{judged} passed")
        return result(MetricStatus.FAIL, f"{passes}/{judged} passed, below {self.pass_ratio:.0%}")

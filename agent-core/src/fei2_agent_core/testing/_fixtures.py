"""Builders shared by the contract checks. Private: not part of the public API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..principal import Principal, PrincipalKind
from ..roles import Seat, SeatKind
from ..work import WorkItem

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


def check(condition: bool, message: str) -> None:
    """Assertion that survives `python -O` and works under any test runner."""
    if not condition:
        raise AssertionError(message)


def principal(pid: str, kind: PrincipalKind = PrincipalKind.AGENT) -> Principal:
    return Principal(id=pid, kind=kind, verified_via="contract-kit")


def seat(sid: str, kind: SeatKind = SeatKind.NATIVE) -> Seat:
    human = kind is SeatKind.HUMAN
    who = principal(f"p-{sid}", PrincipalKind.MEMBER if human else PrincipalKind.AGENT)
    return Seat(id=sid, role_id="role-1", kind=kind, principal=who)


def work_item(wid: str = "w1") -> WorkItem:
    return WorkItem(id=wid, title=f"item {wid}", created_at=T0, idempotency_key=f"item-key-{wid}")

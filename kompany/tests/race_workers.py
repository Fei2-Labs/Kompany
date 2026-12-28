"""Workers that run in their own process, for the tests that race two engines.

Each function opens its own engine on the data folder in KOMPANY_DATA_DIR
(inherited from the test), so the two sides share nothing but the database
file. Results go back through a queue as plain values.
"""

from __future__ import annotations

import os
import signal
import time


def _engine():
    from kompany.core.engine import KompanyEngine

    return KompanyEngine()


def approve(approval_id: str, entrance: str, delegate: str | None, start, out) -> None:
    from kompany.core.approval_identity import Actor

    engine = _engine()
    actor = Actor(entrance, delegate=delegate, owner_words="Yes, go ahead. (made-up)" if delegate else None)
    start.wait(10)
    try:
        engine.approve_request(approval_id, actor=actor)
        out.put(("ok", entrance, delegate))
    except Exception as exc:  # noqa: BLE001 — the result is the test's evidence
        out.put(("error", type(exc).__name__, str(exc)))


def slow_payload_update(approval_id: str, read_done, claim_done, out) -> None:
    """update_payload whose first card read stalls until the other side claimed."""
    from kompany.state.approvals_parts import _crud

    engine = _engine()
    original = _crud._CrudMixin.get
    state = {"first": True}

    def stalled_get(self, request_id):
        row = original(self, request_id)
        if state["first"]:
            state["first"] = False
            read_done.set()
            claim_done.wait(5)
        return row

    _crud._CrudMixin.get = stalled_get
    try:
        engine.approvals.update_payload(approval_id, {"example_note": "from the other process"})
        out.put(("ok",))
    except Exception as exc:  # noqa: BLE001
        out.put(("error", type(exc).__name__, str(exc)))


def claim_after(approval_id: str, read_done, claim_done, out) -> None:
    engine = _engine()
    read_done.wait(5)
    won = engine._claim_once(approval_id, "execution_claimed_at", "example")
    claim_done.set()
    out.put(("claimed", won))


def slow_policy_change(entrance: str, allowed: bool, requires_approval: bool, read_done, go_on, out) -> None:
    """set_tool_policy whose first policy read stalls until the other side wrote."""
    from kompany.core.approval_identity import Actor
    from kompany.state.tool_authorization import ToolAuthorizationStore

    engine = _engine()
    original = ToolAuthorizationStore.get
    state = {"first": True}

    def stalled_get(self, agent_role, tool_name):
        row = original(self, agent_role, tool_name)
        if state["first"]:
            state["first"] = False
            read_done.set()
            go_on.wait(3)
        return row

    ToolAuthorizationStore.get = stalled_get
    try:
        engine.set_tool_policy("cmo", "email.send", allowed, requires_approval=requires_approval,
                               actor=Actor(entrance))
        out.put(("ok", entrance))
    except Exception as exc:  # noqa: BLE001
        out.put(("error", type(exc).__name__, str(exc)))


def policy_change(entrance: str, allowed: bool, requires_approval: bool, read_done, go_on, out) -> None:
    from kompany.core.approval_identity import Actor

    engine = _engine()
    read_done.wait(5)
    try:
        engine.set_tool_policy("cmo", "email.send", allowed, requires_approval=requires_approval,
                               actor=Actor(entrance))
        out.put(("ok", entrance))
    except Exception as exc:  # noqa: BLE001
        out.put(("error", type(exc).__name__, str(exc)))
    finally:
        go_on.set()


def execute_and_die(approval_id: str) -> None:
    """Claim the packet, then die before any work starts (SIGKILL, no cleanup)."""
    from kompany.core.approval_identity import Actor
    from kompany.core.engine import KompanyEngine

    def die(*a, **k):
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(5)

    KompanyEngine._run_claimed_packet = die
    _engine().execute_decision_packet(approval_id, actor=Actor("dashboard"))


def release_and_die(approval_id: str) -> None:
    """Claim the release, then die before the project is marked."""
    from kompany.core.approval_identity import Actor

    engine = _engine()

    def die(*a, **k):
        os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(5)

    engine.projects.update_status = die
    engine.release_delivery(approval_id, actor=Actor("dashboard"))


def slow_status_change(op: str, approval_id: str, read_done, go_on, out) -> None:
    """cancel / snooze / request_revision whose first card read stalls until the other side acted."""
    from kompany.state.approvals_parts import _crud

    engine = _engine()
    original = _crud._CrudMixin.get
    state = {"first": True}

    def stalled_get(self, request_id):
        row = original(self, request_id)
        if state["first"]:
            state["first"] = False
            read_done.set()
            go_on.wait(3)
        return row

    _crud._CrudMixin.get = stalled_get
    try:
        if op == "cancel":
            engine.cancel_approval(approval_id, reason="example")
        elif op == "snooze":
            engine.snooze_approval(approval_id, minutes=30)
        else:
            engine.request_approval_revision(approval_id, counter="Example counter-proposal (made-up)")
        out.put(("ok", op))
    except Exception as exc:  # noqa: BLE001
        out.put(("error", type(exc).__name__, str(exc)))


def approve_after(approval_id: str, read_done, go_on, out) -> None:
    from kompany.core.approval_identity import Actor

    engine = _engine()
    read_done.wait(5)
    try:
        engine.approve_request(approval_id, actor=Actor("dashboard"))
        out.put(("ok", "approve"))
    except Exception as exc:  # noqa: BLE001
        out.put(("error", type(exc).__name__, str(exc)))
    finally:
        go_on.set()


def approve_and_die_at_stamp(approval_id: str) -> None:
    """Approve; die (SIGKILL) at the moment the effect stamps the card."""
    from kompany.core.approval_identity import Actor
    from kompany.state.approvals_parts import _comments_thread

    original = _comments_thread._CommentsThreadMixin.update_payload

    def die_at_stamp(self, request_id, patch):
        if patch.get("effect_applied"):
            os.kill(os.getpid(), signal.SIGKILL)
            time.sleep(5)
        return original(self, request_id, patch)

    _comments_thread._CommentsThreadMixin.update_payload = die_at_stamp
    _engine().approve_request(approval_id, actor=Actor("dashboard"))

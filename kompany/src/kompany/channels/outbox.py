"""Outbound channel drafts — approval-gated, never auto-posted.

PRD ``06-12-channels`` D3, Tier 1 (MVP): anything Anima wants to
publish (diary excerpt, milestone) becomes a ``channel_outbox`` row
with status ``draft`` plus one ``channel_post`` approval card. Approve
= mark approved + "copy/post manually" comment — NO network call is
ever made in this module (constitution publishing gate). Reject =
discarded. Tier 2/3 (standing grants, auto-post) land with the X/Weibo
integration task, not here.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from typing import Any

from kompany.state.models import ApprovalRequest

ACTION_CHANNEL_POST = "channel_post"

# Tier-1 channel-post statuses (the original approval-gated diary flow) PLUS
# the ADR-0008 outward-queue statuses. The outbox table is now the single
# outward queue (ADR-0008 Step 4) instead of a parallel table:
#   queued  — enqueued outward action awaiting the lane,
#   parked  — gated / HOLD'd; an approval card is filed for `kompany approve`,
#   sent    — executed successfully by a project OutwardExecutor,
#   failed  — executor ran but the outward action failed.
OUTBOX_STATUSES = (
    "draft",
    "approved",
    "discarded",
    "queued",
    "parked",
    "sent",
    "failed",
)

# Statuses the outward lane treats as "waiting to be drained".
OUTWARD_QUEUED_STATUSES = ("draft", "queued")

# Statuses in which an outward action is still LIVE (not yet resolved), and so
# still holds its idempotency key. Must match the partial unique index in
# state/database_parts/migrations_extra.py.
OUTWARD_LIVE_STATUSES = ("draft", "queued", "parked")

# Max chars of a diary entry carried into an outbox draft.
DIARY_EXCERPT_CHARS = 400

APPROVE_COMMENT = (
    "Approved — copy/post manually; auto-posting lands with the "
    "X/Weibo integration."
)


def _row_dict(row: Any) -> dict[str, Any] | None:
    """Decode one outbox row, turning the JSON ``payload`` column into a dict."""
    if row is None:
        return None
    d = dict(row)
    raw = d.get("payload")
    if isinstance(raw, str):
        d["payload"] = json.loads(raw) if raw else None
    elif raw is None:
        d["payload"] = None
    return d


class OutboxStore:
    """SQLite-backed ``channel_outbox`` rows."""

    def __init__(self, db: Any):
        self.db = db

    def add(
        self,
        channel: str,
        text: str,
        source: str = "",
        *,
        status: str = "draft",
        action_class: str = "",
        deliverable_class: str = "",
        side_effect: str = "",
        estimated_cost_usd: float = 0.0,
        idempotency_key: str = "",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if status not in OUTBOX_STATUSES:
            raise ValueError(f"invalid outbox status {status!r}")
        row_id = uuid.uuid4().hex[:8]
        payload_json = (
            json.dumps(payload, ensure_ascii=False)
            if payload is not None
            else None
        )
        self.db.execute(
            """INSERT INTO channel_outbox
                   (id, channel, text, source, status, action_class,
                    deliverable_class, side_effect, estimated_cost_usd,
                    idempotency_key, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                channel,
                text,
                source,
                status,
                action_class,
                deliverable_class,
                side_effect,
                float(estimated_cost_usd or 0.0),
                idempotency_key,
                payload_json,
            ),
        )
        self.db.commit()
        return self.get(row_id)  # type: ignore[return-value]

    def find_live_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        """The unresolved row holding ``idempotency_key``, if any.

        A resolved row (sent / failed / discarded / approved) releases its
        key, so a later action may legitimately reuse it.
        """
        if not idempotency_key:
            return None
        placeholders = ", ".join("?" for _ in OUTWARD_LIVE_STATUSES)
        row = self.db.execute(
            f"""SELECT * FROM channel_outbox
                WHERE idempotency_key = ?
                  AND status IN ({placeholders})
                ORDER BY created_at ASC, rowid ASC LIMIT 1""",
            (idempotency_key, *OUTWARD_LIVE_STATUSES),
        ).fetchone()
        return _row_dict(row)

    def get(self, row_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM channel_outbox WHERE id = ?", (row_id,)
        ).fetchone()
        return _row_dict(row)

    def set_status(self, row_id: str, status: str) -> None:
        if status not in OUTBOX_STATUSES:
            raise ValueError(f"invalid outbox status {status!r}")
        self.db.execute(
            """UPDATE channel_outbox
               SET status = ?, updated_at = datetime('now') WHERE id = ?""",
            (status, row_id),
        )
        self.db.commit()

    def set_approval_id(self, row_id: str, approval_id: str) -> None:
        self.db.execute(
            """UPDATE channel_outbox
               SET approval_id = ?, updated_at = datetime('now')
               WHERE id = ?""",
            (approval_id, row_id),
        )
        self.db.commit()

    def set_external_ref(self, row_id: str, external_ref: str | None) -> None:
        self.db.execute(
            """UPDATE channel_outbox
               SET external_ref = ?, updated_at = datetime('now')
               WHERE id = ?""",
            (external_ref, row_id),
        )
        self.db.commit()

    def next_queued(self) -> dict[str, Any] | None:
        """Oldest outward action still waiting for the lane (ADR-0008).

        Returns the earliest-created row in a queued status (``draft`` or
        ``queued``). ``None`` when the queue is empty — the lane no-ops.
        """
        placeholders = ", ".join("?" for _ in OUTWARD_QUEUED_STATUSES)
        row = self.db.execute(
            f"""SELECT * FROM channel_outbox
                WHERE status IN ({placeholders})
                ORDER BY created_at ASC, rowid ASC LIMIT 1""",
            tuple(OUTWARD_QUEUED_STATUSES),
        ).fetchone()
        return _row_dict(row)

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.execute(
            """SELECT * FROM channel_outbox
               ORDER BY created_at DESC, rowid DESC LIMIT ?""",
            (max(1, int(limit)),),
        ).fetchall()
        return [d for d in (_row_dict(r) for r in rows) if d is not None]

    def counts_by_status(self) -> dict[str, int]:
        counts = {s: 0 for s in OUTBOX_STATUSES}
        for row in self.db.execute(
            "SELECT status, COUNT(*) AS n FROM channel_outbox GROUP BY status"
        ).fetchall():
            counts[row["status"]] = int(row["n"])
        return counts


# ---------------------------------------------------------------------------
# Draft creation (files the approval card)
# ---------------------------------------------------------------------------


def create_draft(
    engine: Any, channel: str, text: str, source: str = ""
) -> dict[str, Any]:
    """Persist a draft and file its ``channel_post`` approval card."""
    store = OutboxStore(engine.db)
    row = store.add(channel=channel, text=text, source=source)
    request = engine.approvals.create(
        ApprovalRequest(
            action_type=ACTION_CHANNEL_POST,
            summary=f"Post to {channel}: {text[:80]}",
            payload={
                "outbox_id": row["id"],
                "channel": channel,
                "text": text,
                "source": source,
            },
            requested_by="anima",
            severity="low",
        )
    )
    store.set_approval_id(row["id"], request.id)
    engine.audit.record(
        "channel_outbox.drafted",
        f"Outbox draft created for {channel}",
        detail={"outbox_id": row["id"], "approval_id": request.id},
    )
    return {**row, "approval_id": request.id}


def derive_idempotency_key(
    *, channel: str, action_class: str, source: str, text: str
) -> str:
    """Conservative fallback key for a caller that supplies none.

    Includes ``text``, so it suppresses only an EXACT re-enqueue (crash
    retry, double approval effect). Two genuinely different actions sharing
    a class and source — say comments on two different posts in one cycle —
    keep distinct keys and both go out. Collapsing re-worded duplicates of
    one logical action needs an explicit caller key; the engine cannot infer
    that intent from the text.
    """
    digest = hashlib.sha256(
        "\x1f".join((channel, action_class, source, text)).encode("utf-8")
    ).hexdigest()
    return f"auto:{digest[:32]}"


def enqueue_outward(
    engine: Any,
    channel: str,
    text: str,
    *,
    action_class: str = "",
    deliverable_class: str = "",
    side_effect: str = "",
    estimated_cost_usd: float = 0.0,
    source: str = "",
    idempotency_key: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enqueue an outward action for the outward lane to drain (ADR-0008).

    This is the queue entry path: the daemon's outward lane picks the oldest
    ``queued`` row, resolves auto/gated, runs pre-flight, and either executes
    via a project ``OutwardExecutor`` or PARKS it for ``kompany approve``.
    Unlike :func:`create_draft`, this files NO approval card up front — the
    lane decides whether one is needed.

    ``idempotency_key`` makes re-enqueue safe: while an action with the same
    key is still live, this returns that row instead of queueing a second
    send. Callers that know their action's identity should pass an explicit
    key (``"campaign:spring:x"``, ``"linkedin:comment:<post_urn>"``); see
    :func:`derive_idempotency_key` for the conservative default.

    ``payload`` is an optional structured dict (title, media references,
    per-platform fields) stored as JSON and returned on the row to the
    ``OutwardExecutor``; plain-text actions leave it ``None``.
    """
    store = OutboxStore(engine.db)
    key = idempotency_key or derive_idempotency_key(
        channel=channel, action_class=action_class, source=source, text=text
    )
    existing = store.find_live_by_key(key)
    if existing is not None:
        engine.audit.record(
            "outward_queue.duplicate_suppressed",
            f"Duplicate outward action suppressed for {channel}",
            detail={
                "outbox_id": existing["id"],
                "channel": channel,
                "action_class": action_class,
                "idempotency_key": key,
                "existing_status": existing["status"],
            },
        )
        return existing
    try:
        row = store.add(
            channel=channel,
            text=text,
            source=source,
            status="queued",
            action_class=action_class,
            deliverable_class=deliverable_class,
            side_effect=side_effect,
            estimated_cost_usd=estimated_cost_usd,
            idempotency_key=key,
            payload=payload,
        )
    except sqlite3.IntegrityError:
        # Lost the race to a concurrent lane; the partial unique index is the
        # real guard. Return the row that won rather than raising.
        winner = store.find_live_by_key(key)
        if winner is None:
            raise
        return winner
    engine.audit.record(
        "outward_queue.enqueued",
        f"Outward action queued for {channel}",
        detail={
            "outbox_id": row["id"],
            "channel": channel,
            "action_class": action_class,
        },
    )
    return row


def diary_outbox_hook(engine: Any, date: str, entry: str) -> dict[str, Any]:
    """Flag-gated diary → outbox draft (PRD D3). Caller checks the flag."""
    excerpt = entry.strip()[:DIARY_EXCERPT_CHARS]
    return create_draft(
        engine, channel="x", text=excerpt, source=f"anima_diary:{date}"
    )


# ---------------------------------------------------------------------------
# Approval effects (wired through core/approval_effects.py)
# ---------------------------------------------------------------------------


def approve_channel_post(engine: Any, request: Any) -> dict[str, Any]:
    """Mark the draft approved. NO posting happens here (Tier 1)."""
    payload = request.payload or {}
    outbox_id = payload.get("outbox_id")
    store = OutboxStore(engine.db)
    row = store.get(str(outbox_id)) if outbox_id else None
    if row is None:
        return {"status": "invalid_payload"}
    store.set_status(row["id"], "approved")
    engine.approvals.update_payload(request.id, {"effect_applied": True})
    try:
        engine.approvals.add_comment(
            request.id, body=APPROVE_COMMENT, by_type="system", by_id=None
        )
    except Exception:  # noqa: BLE001 — outcome is audited below
        pass
    engine.audit.record(
        "channel_outbox.approved",
        f"Outbox draft approved for {row['channel']} (manual post)",
        detail={"outbox_id": row["id"], "approval_id": request.id},
    )
    return {"status": "approved_for_manual_post", "outbox_id": row["id"]}


def approve_outward_park(engine: Any, request: Any) -> dict[str, Any]:
    """Founder approves a parked outward action → re-enter the outward queue.

    ADR-0008: a gated / HOLD'd action was parked with an ``outward_action``
    approval card. The founder's "yes" sends it back to ``queued`` so the
    outward lane re-drains it. On the re-run the action class is already
    ``auto`` *for this row only* via the ``approved`` stamp, so it skips the
    policy gate but STILL runs pre-flight (quality is never bypassed). If a
    pre-flight HOLD parked it, the founder's approval clears that specific
    block by stamping the row approved.
    """
    payload = request.payload or {}
    outbox_id = payload.get("outbox_id")
    store = OutboxStore(engine.db)
    row = store.get(str(outbox_id)) if outbox_id else None
    if row is None:
        return {"status": "invalid_payload"}
    store.set_status(row["id"], "queued")
    engine.approvals.update_payload(request.id, {"effect_applied": True})
    engine.audit.record(
        "outward_queue.approved",
        f"Parked outward action approved → re-queued for {row['channel']}",
        detail={"outbox_id": row["id"], "approval_id": request.id},
    )
    return {"status": "requeued", "outbox_id": row["id"]}


def reject_outward_park(engine: Any, request: Any) -> dict[str, Any]:
    """Founder rejects a parked outward action → discard it (never sends)."""
    payload = request.payload or {}
    outbox_id = payload.get("outbox_id")
    store = OutboxStore(engine.db)
    row = store.get(str(outbox_id)) if outbox_id else None
    if row is None:
        return {"status": "invalid_payload"}
    store.set_status(row["id"], "discarded")
    engine.audit.record(
        "outward_queue.discarded",
        f"Parked outward action discarded for {row['channel']}",
        detail={"outbox_id": row["id"], "approval_id": request.id},
    )
    return {"status": "discarded", "outbox_id": row["id"]}


def reject_channel_post(engine: Any, request: Any) -> dict[str, Any]:
    """Discard the draft."""
    payload = request.payload or {}
    outbox_id = payload.get("outbox_id")
    store = OutboxStore(engine.db)
    row = store.get(str(outbox_id)) if outbox_id else None
    if row is None:
        return {"status": "invalid_payload"}
    store.set_status(row["id"], "discarded")
    engine.audit.record(
        "channel_outbox.discarded",
        f"Outbox draft discarded for {row['channel']}",
        detail={"outbox_id": row["id"], "approval_id": request.id},
    )
    return {"status": "discarded", "outbox_id": row["id"]}


__all__ = [
    "ACTION_CHANNEL_POST",
    "APPROVE_COMMENT",
    "OUTBOX_STATUSES",
    "OUTWARD_LIVE_STATUSES",
    "OUTWARD_QUEUED_STATUSES",
    "OutboxStore",
    "approve_channel_post",
    "approve_outward_park",
    "create_draft",
    "derive_idempotency_key",
    "diary_outbox_hook",
    "enqueue_outward",
    "reject_channel_post",
    "reject_outward_park",
]

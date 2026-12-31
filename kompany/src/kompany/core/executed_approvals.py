"""Read-only list of approvals that have already been carried out.

Before going back to a version without the run-once claim, list every
decision packet that was already executed and every delivery that was
already released, keep the list, and do not execute them again on the
older version.

Evidence, no guessing: a packet counts as executed when its card carries the
claim (``execution_claimed_at``), or an audit row
``governed_execution.materialized`` names it, or a project's plan holds it as
``packet.approval_id``. A delivery counts as released when its card carries
``released_at`` or ``release_claimed_at``, or an audit row
``governed_execution.released`` names it. The database is opened read-only.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from kompany.core.approval_identity import LEGACY_STARTED


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    return conn.execute(sql, params).fetchall()


def _json(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _audit_by_approval(conn: sqlite3.Connection, event_type: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in _rows(conn, "SELECT timestamp, detail FROM audit_log WHERE event_type = ? ORDER BY id", (event_type,)):
        detail = _json(row["detail"])
        aid = detail.get("approval_id")
        if aid:
            out.setdefault(str(aid), []).append({"at": row["timestamp"], **detail})
    return out


def list_executed(db_path: str | Path) -> dict[str, list[dict]]:
    """Executed packets and released deliveries, from a read-only connection."""
    uri = Path(db_path).absolute().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        # One read transaction: every SELECT below sees the same snapshot,
        # so a write that lands meanwhile is either wholly in or wholly out.
        conn.execute("BEGIN")
        materialized = _audit_by_approval(conn, "governed_execution.materialized")
        released = _audit_by_approval(conn, "governed_execution.released")
        project_packets: dict[str, list[dict]] = {}
        anonymous_packets: dict[str, list[dict]] = {}
        for row in _rows(conn, "SELECT id, plan, created_at FROM projects"):
            packet = _json(row["plan"]).get("packet") or {}
            if not isinstance(packet, dict):
                continue
            aid = packet.get("approval_id")
            if aid:
                project_packets.setdefault(str(aid), []).append({"project_id": row["id"], "at": row["created_at"]})
            elif packet.get("id"):
                anonymous_packets.setdefault(str(packet["id"]), []).append(
                    {"project_id": row["id"], "at": row["created_at"]})

        packets: list[dict] = []
        deliveries: list[dict] = []
        for row in _rows(
            conn,
            """SELECT id, action_type, summary, status, resolved_by, resolved_at, payload
                 FROM approval_requests
                WHERE action_type IN ('decision_chain_execution', 'delivery_approval')
                ORDER BY created_at""",
        ):
            payload = _json(row["payload"])
            base = {
                "id": row["id"],
                "title": row["summary"],
                "status": row["status"],
                "resolved_by": row["resolved_by"],
                "resolved_at": row["resolved_at"],
            }
            if row["action_type"] == "decision_chain_execution":
                evidence = []
                if payload.get("execution_claimed_at"):
                    evidence.append("claim")
                if row["id"] in materialized:
                    evidence.append("audit")
                if row["id"] in project_packets:
                    evidence.append("project")
                packet_id = str((payload.get("packet") or {}).get("id") or "") if isinstance(payload.get("packet"), dict) else ""
                same_packet = anonymous_packets.get(packet_id, []) if packet_id else []
                if same_packet and not evidence:
                    evidence.append("packet id only")
                    packets.append({
                        **base,
                        "executed_at": min(p["at"] for p in same_packet if p["at"]),
                        "times_executed": None,
                        "outcome": "unclear: a project for the same packet exists without naming the card; "
                                   "started or executed before the upgrade, look at the project first",
                        "project_ids": sorted(p["project_id"] for p in same_packet),
                        "evidence": evidence,
                    })
                    continue
                if not evidence:
                    continue
                times = [payload.get("execution_claimed_at")] + [a["at"] for a in materialized.get(row["id"], [])] \
                    + [p["at"] for p in project_packets.get(row["id"], [])]
                recorded = payload.get("execution_outcome") or {}
                outcome = recorded.get("status") or "unknown (no outcome recorded)"
                if outcome == "unknown":
                    outcome = f"unclear: {recorded.get('reason') or 'it cannot be told whether it ran'}"
                projects = sorted({a.get("project_id") for a in materialized.get(row["id"], []) if a.get("project_id")}
                                  | {p["project_id"] for p in project_packets.get(row["id"], [])})
                packets.append({
                    **base,
                    "executed_at": min(t for t in times if t),
                    "times_executed": max(len(materialized.get(row["id"], [])), len(project_packets.get(row["id"], [])),
                                          1 if payload.get("execution_claimed_at") else 0),
                    "outcome": outcome,
                    "project_ids": projects,
                    "evidence": evidence,
                })
            else:
                evidence = []
                if payload.get("released_at") or payload.get("release_claimed_at"):
                    evidence.append("card")
                if row["id"] in released:
                    evidence.append("audit")
                if not evidence:
                    continue
                times = [payload.get("released_at"), payload.get("release_claimed_at")] + \
                    [a["at"] for a in released.get(row["id"], [])]
                deliveries.append({
                    **base,
                    "released_at": min(t for t in times if t),
                    "outcome": "released" if payload.get("released_at") or row["id"] in released
                    else "release started, no result",
                    "project_id": payload.get("project_id"),
                    "evidence": evidence,
                })
        return {"packets": packets, "deliveries": deliveries}
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


LEGACY_BY = "before-update"


def mark_legacy_executions(engine: Any, only: str | None = None) -> dict[str, list[str]]:
    """Give approved packets from before the run-once claim the claim they lack.

    For each approved ``decision_chain_execution`` card without a claim:

    * evidence that it ran (an audit row ``governed_execution.materialized``
      or a project plan naming it) -> claimed, outcome "executed before the
      update";
    * no evidence, but approved before the oldest audit row, so the history
      cannot tell -> claimed, outcome "unknown": it needs a new approval;
    * no evidence and the history covers its approval -> left alone: it has
      not run and may run once.

    Idempotent: a card that has a claim is never touched again. One audit row
    names the cards marked by this call.
    """
    executed: list[str] = []
    unknown: list[str] = []
    db = engine.db
    with db.write_transaction():
        rows = db.execute(
            """SELECT id, resolved_at, json_extract(payload, '$.packet.id') AS packet_id FROM approval_requests
                WHERE action_type = 'decision_chain_execution' AND status = 'approved'
                  AND json_extract(payload, '$.execution_claimed_at') IS NULL"""
            + (" AND id = ?" if only else ""),
            (only,) if only else (),
        ).fetchall()
        if not rows:
            return {"executed": executed, "unknown": unknown}
        evidence: dict[str, list[tuple[str, str | None]]] = {}
        for row in db.execute(
            "SELECT timestamp, detail FROM audit_log WHERE event_type = 'governed_execution.materialized'"
        ).fetchall():
            detail = _json(row["detail"])
            if detail.get("approval_id"):
                evidence.setdefault(str(detail["approval_id"]), []).append((row["timestamp"], detail.get("project_id")))
        anonymous_packets: dict[str, list[str]] = {}
        for row in db.execute("SELECT id, plan, created_at FROM projects").fetchall():
            packet = _json(row["plan"]).get("packet") or {}
            if not isinstance(packet, dict):
                continue
            if packet.get("approval_id"):
                evidence.setdefault(str(packet["approval_id"]), []).append((row["created_at"], row["id"]))
            elif packet.get("id"):
                # Older projects name only the packet. A revision copies the
                # whole packet, so the same packet id can belong to two cards:
                # this proves that one of them ran, not which.
                anonymous_packets.setdefault(str(packet["id"]), []).append(row["id"])
        oldest = db.execute("SELECT MIN(timestamp) AS t FROM audit_log").fetchone()["t"]
        for row in rows:
            aid = row["id"]
            found = evidence.get(aid)
            if found:
                at = min(t for t, _ in found if t)
                outcome = {"status": LEGACY_STARTED,
                           "project_ids": sorted({p for _, p in found if p})}
                executed.append(aid)
            elif row["packet_id"] and str(row["packet_id"]) in anonymous_packets:
                at = None
                outcome = {"status": "unknown",
                           "reason": "a project for the same packet exists without naming the card; "
                                     "started or executed before the upgrade, look at the project first",
                           "project_ids": sorted(anonymous_packets[str(row["packet_id"])])}
                unknown.append(aid)
            elif oldest is None or (row["resolved_at"] or "") < oldest:
                at = None
                outcome = {"status": "unknown",
                           "reason": "approved before the recorded history; it cannot be told whether it ran"}
                unknown.append(aid)
            else:
                continue
            db.execute(
                """UPDATE approval_requests
                      SET payload = json_set(COALESCE(payload, '{}'),
                                             '$.execution_claimed_at', COALESCE(?, datetime('now')),
                                             '$.execution_claimed_by', ?,
                                             '$.execution_outcome', json(?))
                    WHERE id = ? AND json_extract(payload, '$.execution_claimed_at') IS NULL""",
                (at, LEGACY_BY, json.dumps(outcome), aid),
            )
        if executed or unknown:
            engine.audit.record(
                "governed_execution.legacy_marked",
                "Marked packets approved before the run-once claim",
                detail={"executed": executed, "unknown": unknown},
            )
    return {"executed": executed, "unknown": unknown}


__all__ = ["LEGACY_BY", "list_executed", "mark_legacy_executions"]

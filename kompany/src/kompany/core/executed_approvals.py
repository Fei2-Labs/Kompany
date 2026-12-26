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
    uri = f"file:{Path(db_path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        materialized = _audit_by_approval(conn, "governed_execution.materialized")
        released = _audit_by_approval(conn, "governed_execution.released")
        project_packets: dict[str, list[dict]] = {}
        for row in _rows(conn, "SELECT id, plan, created_at FROM projects"):
            packet = _json(row["plan"]).get("packet") or {}
            aid = packet.get("approval_id") if isinstance(packet, dict) else None
            if aid:
                project_packets.setdefault(str(aid), []).append({"project_id": row["id"], "at": row["created_at"]})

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
                if not evidence:
                    continue
                times = [payload.get("execution_claimed_at")] + [a["at"] for a in materialized.get(row["id"], [])] \
                    + [p["at"] for p in project_packets.get(row["id"], [])]
                outcome = (payload.get("execution_outcome") or {}).get("status") or "unknown (no outcome recorded)"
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
        conn.close()


__all__ = ["list_executed"]

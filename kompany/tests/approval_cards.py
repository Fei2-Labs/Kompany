"""Shared helpers for the approval identity tests: fake cards, audit reads."""

from __future__ import annotations

from kompany.state.models import ApprovalRequest

# One card of every kind the engine files today. The content is made up.
CARD_TYPES = (
    "tool_action",
    "paid_expense",
    "project_create",
    "system_alert",
    "harness_budget_increase",
    "project_envelope_topup",
    "harness_permission",
    "self_update_proposal",
    "channel_post",
    "outward_action",
    "extension_activate",
    "csuite_review",
    "workflow_step",
    "credential_lease",
    "decision_chain_execution",
    "directive_execution",
    "delivery_approval",
    "glossary_review",
    "target_feasibility",
)


def file_card(engine, action_type: str, summary: str = "Example card") -> str:
    request = engine.approvals.create(
        ApprovalRequest(
            action_type=action_type,
            summary=f"{summary} ({action_type})",
            payload={"example": True, "url": "https://example.com/item"},
            requested_by="ceo",
        )
    )
    return request.id


def file_all_cards(engine) -> dict[str, str]:
    return {kind: file_card(engine, kind) for kind in CARD_TYPES}


def status(engine, approval_id: str) -> str:
    return engine.approvals.get(approval_id).status.value


def audit_rows(engine, event_type: str) -> list[dict]:
    import json

    rows = engine.db.execute(
        "SELECT detail FROM audit_log WHERE event_type = ? ORDER BY id", (event_type,)
    ).fetchall()
    out = []
    for row in rows:
        raw = row["detail"]
        out.append(json.loads(raw) if isinstance(raw, str) and raw else (raw or {}))
    return out


def refused_for(engine, approval_id: str) -> list[dict]:
    return [d for d in audit_rows(engine, "approval.refused") if d.get("approval_id") == approval_id]


def approved_for(engine, approval_id: str) -> list[dict]:
    return [d for d in audit_rows(engine, "approval.approved") if d.get("approval_id") == approval_id]

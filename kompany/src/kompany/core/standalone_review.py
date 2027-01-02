"""Standalone C-suite review for existing outward text (issue #94).

The engine normally runs the ADR-0007 review gate only after a task it
executed or in the outward preflight. Operators also write copy outside the
engine (an article, a long X post, a landing page edit) and want the same
review before it ships. This module runs the same reviewers
(``csuite_review._run_review``) on caller-supplied text and keeps a
queryable record: verdict, findings, roles, real LLM cost, and a SHA-256
hash of the exact reviewed text.

A HOLD blocks nothing by itself — publishing stays outside the engine.
If the text changes, its hash no longer matches and a fresh review is
needed before the text can claim PASS. No tasks, plans, approvals, or
outward actions are created.
"""

from __future__ import annotations

import hashlib
from typing import Any

from kompany.core import csuite_review, csuite_rework as rework
from kompany.core.deliverables import DeliverableClass, review_roles_for
from kompany.state.review_records import ReviewRecordStore


class _ReviewTask:
    """Minimal task stand-in for the reviewers (no persisted task)."""

    def __init__(self, title: str, text: str):
        self.id = None
        self.title = title
        self.result = {"output": text}


def content_hash(text: str) -> str:
    """SHA-256 of the exact reviewed text (UTF-8, no normalization)."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def resolve_class(value: DeliverableClass | str) -> DeliverableClass:
    """Resolve a deliverable class from the enum or its string value."""
    if isinstance(value, DeliverableClass):
        return value
    if isinstance(value, str):
        try:
            return DeliverableClass(value.strip().lower())
        except ValueError:
            pass
    valid = ", ".join(cls.value for cls in DeliverableClass)
    raise ValueError(f"unknown deliverable class {value!r}; expected one of: {valid}")


def review_text(
    engine: Any,
    text: str,
    deliverable_class: DeliverableClass | str,
    surface: str,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Review existing outward text and persist one queryable record.

    The LLM calls flow through the normal agent/cost-tracker path; when
    ``project_id`` is given, the cost is attributed to that project. Raises
    ``ValueError`` for an unknown class/surface or a missing project.
    """
    cls = resolve_class(deliverable_class)
    surface_value = (surface or "").strip()
    if not surface_value:
        raise ValueError("surface is required")
    project_value = (project_id or "").strip() or None
    if project_value is not None:
        projects = getattr(engine, "projects", None)
        if projects is not None and hasattr(projects, "get"):
            if projects.get(project_value) is None:
                raise ValueError(f"project {project_value!r} not found")

    roles = review_roles_for(cls)
    task = _ReviewTask(f"{surface_value} copy", text)
    cost_total = [0.0]
    findings, _, errored = csuite_review._run_review(
        engine,
        task,
        cls,
        roles,
        text,
        project_id=project_value,
        cost_total=cost_total,
    )
    findings = rework.strip_tooling(findings)
    any_hold = any(f.get("verdict") == "HOLD" for f in findings)
    blocking = any_hold or errored or any(f.get("defects") for f in findings)
    record = ReviewRecordStore(engine.db).add(
        deliverable_class=cls.value,
        surface=surface_value,
        content_hash=content_hash(text),
        verdict="HOLD" if blocking else "PASS",
        findings=findings,
        roles=roles,
        cost_usd=cost_total[0],
        project_id=project_value,
        errored=errored,
    )
    audit = getattr(engine, "audit", None)
    if audit is not None:
        try:
            audit.record(
                "csuite_review.standalone",
                f"Standalone C-suite review {record['verdict']} ({cls.value})",
                detail={
                    "review_id": record["id"],
                    "verdict": record["verdict"],
                    "deliverable_class": cls.value,
                    "surface": surface_value,
                    "content_hash": record["content_hash"],
                    "roles": roles,
                    "cost_usd": record["cost_usd"],
                },
                project_id=project_value,
            )
        except Exception:  # noqa: BLE001 — the record is already persisted
            pass
    return record


def get_review(engine: Any, review_id: str) -> dict[str, Any] | None:
    """Return one persisted review record, or ``None``."""
    return ReviewRecordStore(engine.db).get(review_id)


def list_reviews(
    engine: Any,
    *,
    project_id: str | None = None,
    content_hash: str | None = None,
    verdict: str | None = None,
    deliverable_class: str | None = None,
    surface: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Query persisted review records, newest first."""
    return ReviewRecordStore(engine.db).list(
        project_id=project_id,
        content_hash=content_hash,
        verdict=verdict,
        deliverable_class=deliverable_class,
        surface=surface,
        limit=limit,
    )


def check_review(
    engine: Any,
    text: str,
    *,
    deliverable_class: DeliverableClass | str | None = None,
    surface: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Return whether this exact text has a matching PASS record.

    The text must hash to the reviewed text; any edit changes the hash and
    returns ``passed=False`` until a fresh review passes.
    """
    cls_value = resolve_class(deliverable_class).value if deliverable_class is not None else None
    digest = content_hash(text)
    record = ReviewRecordStore(engine.db).latest_pass(
        content_hash=digest,
        project_id=(project_id or "").strip() or None,
        deliverable_class=cls_value,
        surface=(surface or "").strip() or None,
    )
    return {
        "passed": record is not None,
        "content_hash": digest,
        "review": record,
    }


__all__ = [
    "check_review",
    "content_hash",
    "get_review",
    "list_reviews",
    "resolve_class",
    "review_text",
]

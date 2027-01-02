"""Standalone C-suite review routes (issue #94).

``POST /reviews`` reviews existing outward text and persists one queryable
record (verdict, findings, roles, cost, content hash). No tasks, plans, or
outward actions are created. ``GET /reviews`` and ``GET /reviews/{id}`` read
stored records; ``POST /reviews/check`` answers whether the exact current
text still has a matching PASS.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from kompany.core import standalone_review
from kompany.interfaces.api_parts.deps import get_engine

router = APIRouter()


class ReviewRequest(BaseModel):
    text: str
    deliverable_class: str
    surface: str
    project_id: str | None = None


class ReviewCheckRequest(BaseModel):
    text: str
    deliverable_class: str | None = None
    surface: str | None = None
    project_id: str | None = None


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@router.post("/reviews")
def create_review(body: ReviewRequest) -> dict[str, Any]:
    try:
        return standalone_review.review_text(
            get_engine(),
            body.text,
            body.deliverable_class,
            body.surface,
            project_id=body.project_id,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/reviews")
def list_reviews(
    project_id: str | None = None,
    content_hash: str | None = None,
    hash: str | None = None,
    verdict: str | None = None,
    deliverable_class: str | None = None,
    surface: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    cls_value = None
    if deliverable_class is not None:
        try:
            cls_value = standalone_review.resolve_class(deliverable_class).value
        except ValueError as exc:
            raise _bad_request(exc) from exc
    try:
        return standalone_review.list_reviews(
            get_engine(),
            project_id=project_id,
            content_hash=content_hash if content_hash is not None else hash,
            verdict=verdict,
            deliverable_class=cls_value,
            surface=surface,
            limit=limit,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.post("/reviews/check")
def check_review(body: ReviewCheckRequest) -> dict[str, Any]:
    try:
        return standalone_review.check_review(
            get_engine(),
            body.text,
            deliverable_class=body.deliverable_class,
            surface=body.surface,
            project_id=body.project_id,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/reviews/{review_id}")
def get_review(review_id: str) -> dict[str, Any]:
    row = standalone_review.get_review(get_engine(), review_id)
    if row is None:
        raise HTTPException(status_code=404, detail="review not found")
    return row

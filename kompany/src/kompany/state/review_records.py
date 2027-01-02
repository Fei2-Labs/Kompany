"""Persisted records of standalone C-suite reviews (issue #94).

A standalone review runs the same adversarial reviewers as the engine's
outward gate, but on text written outside the engine. Each run stores one
row here: the verdict, findings, roles consulted, real LLM cost, and a
SHA-256 hash of the exact reviewed text. A later publish step or audit can
look up the latest PASS for a hash before claiming the text passed.

A HOLD blocks nothing by itself: publishing stays outside the engine.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from kompany.state.database import Database

VERDICTS: tuple[str, ...] = ("PASS", "HOLD")


class ReviewRecordStore:
    """SQLite store for standalone review records."""

    def __init__(self, db: Database):
        self.db = db

    def add(
        self,
        *,
        deliverable_class: str,
        surface: str,
        content_hash: str,
        verdict: str,
        findings: list[dict[str, Any]],
        roles: list[str],
        cost_usd: float = 0.0,
        project_id: str | None = None,
        errored: bool = False,
    ) -> dict[str, Any]:
        if verdict not in VERDICTS:
            raise ValueError(f"invalid verdict {verdict!r}; expected one of {VERDICTS}")
        rid = f"rev-{uuid.uuid4().hex[:12]}"
        self.db.execute(
            """INSERT INTO review_records
               (id, project_id, deliverable_class, surface, content_hash,
                verdict, findings_json, roles_json, cost_usd, errored)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                rid,
                project_id,
                deliverable_class,
                surface,
                content_hash,
                verdict,
                json.dumps(findings or [], default=str),
                json.dumps(roles or []),
                float(cost_usd or 0.0),
                1 if errored else 0,
            ),
        )
        self.db.commit()
        return self.get(rid) or {}

    def get(self, review_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM review_records WHERE id = ?", (review_id,)
        ).fetchone()
        return self._row(row) if row else None

    def list(
        self,
        *,
        project_id: str | None = None,
        content_hash: str | None = None,
        verdict: str | None = None,
        deliverable_class: str | None = None,
        surface: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if verdict is not None and verdict not in VERDICTS:
            raise ValueError(f"invalid verdict {verdict!r}; expected one of {VERDICTS}")
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("project_id", project_id),
            ("content_hash", content_hash),
            ("verdict", verdict),
            ("deliverable_class", deliverable_class),
            ("surface", surface),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        sql = "SELECT * FROM review_records"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self.db.execute(sql, tuple(params)).fetchall()
        return [self._row(r) for r in rows]

    def latest_pass(
        self,
        *,
        content_hash: str,
        project_id: str | None = None,
        deliverable_class: str | None = None,
        surface: str | None = None,
    ) -> dict[str, Any] | None:
        rows = self.list(
            project_id=project_id,
            content_hash=content_hash,
            verdict="PASS",
            deliverable_class=deliverable_class,
            surface=surface,
            limit=1,
        )
        return rows[0] if rows else None

    @staticmethod
    def _row(r: Any) -> dict[str, Any]:
        d = dict(r)
        d["findings"] = _loads(d.pop("findings_json", "[]"), [])
        d["roles"] = _loads(d.pop("roles_json", "[]"), [])
        d["cost_usd"] = float(d.get("cost_usd") or 0.0)
        d["cost"] = d["cost_usd"]
        d["hash"] = d["content_hash"]
        d["errored"] = bool(d.get("errored"))
        return d


def _loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


__all__ = ["VERDICTS", "ReviewRecordStore"]

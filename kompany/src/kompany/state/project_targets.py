"""Per-project revenue targets — separate from company targets and envelopes.

A project target belongs to exactly ONE project. It has its own amount,
explicit currency, owner, period ``[starts_at, deadline]`` and revenue
definition (model with validation, no silent defaults).

Storage is the existing ``company_config`` key-value table: one row per
project under ``project_targets.<project_id>`` holding the JSON blob of
:class:`ProjectTarget`. An absent key means "no per-project target"; the
legacy ``targets.*`` keys and :class:`CompanyTargets` are untouched, so no
schema migration is needed.

Revenue definition (``kind="net_income"``):

* ledger rows with ``category = 'income'`` on THIS project only
* net of refunds (negative ``income`` rows; a refund counts on its own
  booking date, so an in-period refund lowers progress and an out-of-period
  refund does not)
* founder capital excluded (``approved_by = 'master'``)
* inside the inclusive period ``[starts_at, deadline]``
* optional explicit source rules: ``include`` (null = all sources, list =
  only those ledger ``source`` values) and ``exclude`` (list removed from
  the included set). Rules are trimmed and lowercased; ledger-side matching
  is case-insensitive (``LOWER(source)``), so a mixed-case booked source
  such as ``WooCommerce`` matches the rule ``woocommerce``. Ledger
  ``source`` values seen in production are e.g. ``woocommerce``,
  ``amazon`` and ``b2b_invoice``; the engine does not hardcode them — the
  caller sets the rules explicitly.

No FX conversion is performed: ``ledger.amount`` is summed as booked in the
company base currency and compared with the target amount in ``currency``.
The engine's setter refuses a target whose currency differs from
``settings.currency`` rather than converting implicitly.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from kompany.state.database import Database

_KEY_PREFIX = "project_targets."
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clean_sources(value: Any, *, field: str, allow_empty: bool) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of ledger source strings")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field} entries must be non-empty strings")
        cleaned.append(item.strip().lower())
    if len(set(cleaned)) != len(cleaned):
        raise ValueError(f"{field} contains duplicate sources")
    if not allow_empty and not cleaned:
        raise ValueError("include must be null (all sources) or a non-empty list")
    return cleaned


class RevenueSourceRule(BaseModel):
    """Explicit source include/exclude rules for one revenue definition.

    Both fields are REQUIRED in the stored JSON (no silent defaults):
    ``include=None`` explicitly means all sources, ``include=[...]`` limits
    to those ledger ``source`` values, and ``exclude=[...]`` removes sources
    from the resulting set (``exclude=[]`` excludes nothing).
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    include: list[str] | None = Field(
        ..., description="Ledger source values to include; null = all sources"
    )
    exclude: list[str] = Field(
        ..., description="Ledger source values to exclude; [] = exclude none"
    )

    @field_validator("include")
    @classmethod
    def _validate_include(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        return _clean_sources(value, field="include", allow_empty=False)

    @field_validator("exclude")
    @classmethod
    def _validate_exclude(cls, value: Any) -> list[str]:
        return _clean_sources(value, field="exclude", allow_empty=True)

    @model_validator(mode="after")
    def _no_overlap(self) -> RevenueSourceRule:
        if self.include is not None:
            both = sorted(set(self.include) & set(self.exclude))
            if both:
                raise ValueError(f"sources {both} are in both include and exclude")
        return self


class ProjectRevenueScope(BaseModel):
    """What counts as this project target's revenue. ``kind`` is explicit."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["net_income"]
    sources: RevenueSourceRule


def _normalise_bound(value: str, *, end: bool) -> str:
    """Parse an ISO 8601 date/datetime into canonical UTC ISO form.

    A date-only value covers the whole day: ``starts_at`` becomes
    ``T00:00:00`` and ``deadline`` becomes ``T23:59:59``. Aware timestamps
    are converted to UTC; naive timestamps are taken as UTC (the ledger
    stores UTC timestamps without a zone). Microseconds are dropped.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("must be a non-empty ISO 8601 date or datetime")
    raw = value.strip()
    date_only = bool(_DATE_ONLY_RE.match(raw))
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{value!r} is not a valid ISO 8601 date or datetime") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    if date_only and end:
        parsed = parsed.replace(hour=23, minute=59, second=59)
    return parsed.replace(microsecond=0).isoformat()


class ProjectTarget(BaseModel):
    """One project-scoped revenue target. All fields are required."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    project_id: str
    name: str
    owner: str
    amount: float = Field(gt=0)
    currency: str
    starts_at: str
    deadline: str
    revenue_scope: ProjectRevenueScope

    @field_validator("project_id")
    @classmethod
    def _validate_project_id(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not _PROJECT_ID_RE.match(cleaned):
            raise ValueError(
                "project_id must start with a letter or digit and contain only "
                "letters, digits, '_', '-', '.'"
            )
        return cleaned

    @field_validator("name", "owner")
    @classmethod
    def _validate_non_empty(cls, value: str, info: ValidationInfo) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError(f"{info.field_name} must not be empty")
        return cleaned

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        cleaned = (value or "").strip().upper()
        if not _CURRENCY_RE.match(cleaned):
            raise ValueError("currency must be an explicit 3-letter ISO 4217 code")
        return cleaned

    @field_validator("starts_at", "deadline")
    @classmethod
    def _validate_bounds(cls, value: str, info: ValidationInfo) -> str:
        return _normalise_bound(value, end=(info.field_name == "deadline"))

    @model_validator(mode="after")
    def _deadline_after_start(self) -> ProjectTarget:
        if self.deadline <= self.starts_at:
            raise ValueError("deadline must be after starts_at")
        return self


# ---------------------------------------------------------------------------
# Storage: company_config rows keyed project_targets.<project_id>
# ---------------------------------------------------------------------------


def _key(project_id: str) -> str:
    return f"{_KEY_PREFIX}{project_id}"


def _row_target(raw: str | None) -> ProjectTarget | None:
    if not raw:
        return None
    try:
        return ProjectTarget.model_validate_json(raw)
    except Exception:  # noqa: BLE001 — corrupt row behaves as absent
        return None


def get_project_target(db: Database, project_id: str) -> ProjectTarget | None:
    """Return the stored target for one project, or ``None`` when absent."""
    row = db.execute(
        "SELECT value FROM company_config WHERE key = ?", (_key(project_id),)
    ).fetchone()
    return _row_target(row["value"]) if row else None


def list_project_targets(db: Database) -> list[ProjectTarget]:
    """Every stored project target, ordered by project_id (corrupt rows skipped)."""
    rows = db.execute(
        "SELECT value FROM company_config WHERE substr(key, 1, ?) = ?",
        (len(_KEY_PREFIX), _KEY_PREFIX),
    ).fetchall()
    targets: list[ProjectTarget] = []
    for row in rows:
        parsed = _row_target(row["value"])
        if parsed is not None:
            targets.append(parsed)
    return sorted(targets, key=lambda t: t.project_id)


def set_project_target(db: Database, target: ProjectTarget) -> ProjectTarget:
    """Persist one project target. The project must already exist."""
    exists = db.execute(
        "SELECT id FROM projects WHERE id = ?", (target.project_id,)
    ).fetchone()
    if exists is None:
        raise ValueError(f"Unknown project {target.project_id!r}")
    db.execute(
        """INSERT INTO company_config (key, value, updated_at)
           VALUES (?, ?, datetime('now'))
           ON CONFLICT(key) DO UPDATE SET
             value = excluded.value,
             updated_at = datetime('now')""",
        (_key(target.project_id), target.model_dump_json()),
    )
    db.commit()
    return target


def delete_project_target(db: Database, project_id: str) -> bool:
    """Delete one project target. Returns ``True`` when a row was removed."""
    cursor = db.execute(
        "DELETE FROM company_config WHERE key = ?", (_key(project_id),)
    )
    db.commit()
    return cursor.rowcount > 0


# ---------------------------------------------------------------------------
# Evaluation: revenue in scope / period + progress
# ---------------------------------------------------------------------------


def _ledger_stamp(iso: str) -> str:
    """Canonical target bound -> the ledger's ``YYYY-MM-DD HH:MM:SS`` form."""
    return iso.replace("T", " ")[:19]


def project_target_revenue(db: Database, target: ProjectTarget) -> dict[str, float]:
    """Revenue rows counted for ``target``: ``gross``, ``refunded``, ``net``.

    Filters: this project only, ``category='income'``, founder capital
    (``approved_by='master'``) excluded, inclusive period
    ``[starts_at, deadline]``, explicit source rules (case-insensitive on
    the ledger side). A reversal row (``reverses_id``) counts in its
    original's period and source side, matching the ledger's reversal
    convention; a refund row (negative income) counts on its own booking
    date. Source resolution follows the whole chain: the row's own source,
    the reversed row's source, the refunded order's source for a refund,
    and the refunded order's source for a reversal of a refund. Founder
    capital is checked on the reversed row too so a reversed sale cannot
    flip sides. ``gross``/``refunded`` classify rows by the original
    amount's sign (``COALESCE(o.amount, l.amount)``), matching
    ``Ledger.revenue_for_project``: reversing a sale lowers gross, and
    reversing a refund lowers refunded.
    """
    rules = target.revenue_scope.sources
    params: list[Any] = [
        target.project_id,
        _ledger_stamp(target.starts_at),
        _ledger_stamp(target.deadline),
    ]
    source_sql = ""
    if rules.include is not None:
        marks = ", ".join("?" for _ in rules.include)
        source_sql += (
            " AND LOWER(COALESCE(l.source, o.source, rf.source, ro.source, ''))"
            f" IN ({marks})"
        )
        params.extend(rules.include)
    if rules.exclude:
        marks = ", ".join("?" for _ in rules.exclude)
        source_sql += (
            " AND LOWER(COALESCE(l.source, o.source, rf.source, ro.source, ''))"
            f" NOT IN ({marks})"
        )
        params.extend(rules.exclude)
    row = db.execute(
        f"""SELECT
              COALESCE(SUM(CASE WHEN COALESCE(o.amount, l.amount) > 0
                                THEN l.amount END), 0.0) AS gross,
              COALESCE(SUM(CASE WHEN COALESCE(o.amount, l.amount) < 0
                                THEN -l.amount END), 0.0) AS refunded
            FROM ledger l
            LEFT JOIN ledger o ON o.id = l.reverses_id
            LEFT JOIN ledger rf ON l.refund_of IS NOT NULL
                 AND rf.project_id = l.project_id
                 AND rf.external_id = l.refund_of
            LEFT JOIN ledger ro ON o.refund_of IS NOT NULL
                 AND ro.project_id = l.project_id
                 AND ro.external_id = o.refund_of
            WHERE l.project_id = ?
              AND l.category = 'income'
              AND COALESCE(o.approved_by, l.approved_by, '') != 'master'
              AND COALESCE(o.timestamp, l.timestamp) >= ?
              AND COALESCE(o.timestamp, l.timestamp) <= ?
              {source_sql}""",
        tuple(params),
    ).fetchone()
    gross = float(row["gross"] or 0.0) if row else 0.0
    refunded = float(row["refunded"] or 0.0) if row else 0.0
    return {"gross": gross, "refunded": refunded, "net": gross - refunded}


def _period_state(target: ProjectTarget, now: datetime | None) -> str:
    current = (now or datetime.now(UTC))
    if current.tzinfo is not None:
        current = current.astimezone(UTC).replace(tzinfo=None)
    stamp = current.replace(microsecond=0).isoformat()
    if stamp < target.starts_at:
        return "upcoming"
    if stamp > target.deadline:
        return "ended"
    return "active"


def evaluate_project_target(
    db: Database, target: ProjectTarget, *, now: datetime | None = None
) -> dict[str, Any]:
    """Evaluate one project target into the additive status/project view."""
    revenue = project_target_revenue(db, target)
    net = revenue["net"]
    project_row = db.execute(
        "SELECT name FROM projects WHERE id = ?", (target.project_id,)
    ).fetchone()
    project_name = (
        project_row["name"] if project_row and project_row["name"] else target.name
    )
    return {
        "project_id": target.project_id,
        "project_name": project_name,
        "name": target.name,
        "owner": target.owner,
        "amount": target.amount,
        "currency": target.currency,
        "current_revenue": net,
        "revenue_gross": revenue["gross"],
        "revenue_refunded": revenue["refunded"],
        "progress_pct": round(net / target.amount * 100, 1),
        "starts_at": target.starts_at,
        "deadline": target.deadline,
        "period_state": _period_state(target, now),
        "revenue_scope": target.revenue_scope.model_dump(mode="json"),
    }


def get_project_target_view(
    db: Database, project_id: str, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Evaluated view for one project's target, or ``None`` when absent."""
    target = get_project_target(db, project_id)
    if target is None:
        return None
    return evaluate_project_target(db, target, now=now)


def list_evaluated_project_targets(
    db: Database, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Evaluated views for every stored project target, ordered by project_id."""
    return [
        evaluate_project_target(db, target, now=now)
        for target in list_project_targets(db)
    ]


def project_target_fields(
    db: Database, project_id: str, *, now: datetime | None = None
) -> dict[str, Any]:
    """Additive project-surface fields: target view + explicit state.

    When no target exists the state is ``"no_project_target"`` so callers
    never fall back to company revenue as project progress.
    """
    view = get_project_target_view(db, project_id, now=now)
    if view is None:
        return {"revenue_target": None, "revenue_target_state": "no_project_target"}
    return {"revenue_target": view, "revenue_target_state": "configured"}


__all__ = [
    "ProjectRevenueScope",
    "ProjectTarget",
    "RevenueSourceRule",
    "delete_project_target",
    "evaluate_project_target",
    "get_project_target",
    "get_project_target_view",
    "list_evaluated_project_targets",
    "list_project_targets",
    "project_target_fields",
    "project_target_revenue",
    "set_project_target",
]

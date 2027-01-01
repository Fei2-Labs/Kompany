"""Per-project revenue target engine methods (ADR-0003 mixin split)."""

from __future__ import annotations

from typing import Any

from kompany.state.project_targets import (
    ProjectTarget,
    delete_project_target as _delete_project_target,
    evaluate_project_target,
    get_project_target_view,
    list_evaluated_project_targets,
    set_project_target as _set_project_target,
)


class ProjectTargetsMixin:
    """Set, read and delete per-project revenue targets (audited writes)."""

    def _company_currency(self) -> str:
        return (getattr(self.settings, "currency", "") or "EUR").strip().upper()

    def set_project_target(self, target: ProjectTarget) -> dict[str, Any]:
        """Persist one per-project target (audited) and return its view.

        Refuses a currency that differs from ``settings.currency`` because
        ledger amounts are summed as booked — there is no implicit FX.
        """
        base = self._company_currency()
        if target.currency != base:
            raise ValueError(
                f"target currency {target.currency} differs from company currency "
                f"{base}; no implicit FX conversion is applied"
            )
        _set_project_target(self.db, target)
        self.audit.record(
            "project_target.set",
            f"Set revenue target {target.amount:.2f} {target.currency} "
            f"for project {target.project_id}",
            detail=target.model_dump(mode="json"),
            project_id=target.project_id,
        )
        return evaluate_project_target(self.db, target)

    def get_project_target(self, project_id: str) -> dict[str, Any] | None:
        """Evaluated view for one project's target, or ``None`` when none."""
        return get_project_target_view(self.db, project_id)

    def list_project_targets(self) -> list[dict[str, Any]]:
        """Evaluated views for every configured project target."""
        return list_evaluated_project_targets(self.db)

    def delete_project_target(self, project_id: str) -> bool:
        """Delete one project target (audited when a row existed)."""
        deleted = _delete_project_target(self.db, project_id)
        if deleted:
            self.audit.record(
                "project_target.deleted",
                f"Deleted revenue target for project {project_id}",
                detail={"project_id": project_id},
                project_id=project_id,
            )
        return deleted

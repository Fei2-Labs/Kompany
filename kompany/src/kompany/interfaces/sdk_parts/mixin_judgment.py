"""KompanyJudgmentOps — metered external judgment for the SDK (issue #95)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from kompany.core.engine import KompanyEngine


class KompanyJudgmentOps:
    """Mixin: ``judge()`` and the per-project judgment budget cap."""

    _engine: "KompanyEngine"

    def judge(
        self,
        project_id: str,
        questions: Mapping[str, Any],
        state: Any,
        *,
        task_id: str | None = None,
        provider: str = "typesafe",
        model: str = "jev-latest",
        requested_by: str = "sdk",
        cap_usd: float | None = None,
    ) -> dict[str, Any]:
        """Run one metered external judgment call for ``project_id``.

        Returns typed ``answers`` with probabilities and books the actual cost
        as ``tool_cost``. Over the cap returns ``status: pending_approval``
        with an ``approval_id``; a missing credential or provider error
        returns ``ok: False`` with ``detail`` (never a fabricated answer).
        """
        from kompany.core.external_judgment import run_judgment

        return run_judgment(
            self._engine,
            project_id,
            questions,
            state,
            task_id=task_id,
            provider=provider,
            model=model,
            requested_by=requested_by,
            cap_usd=cap_usd,
        )

    def set_judgment_cap(self, project_id: str, cap_usd: float) -> dict[str, Any]:
        """Persist a per-project judgment budget cap (USD)."""
        from kompany.core.external_judgment import set_project_judgment_cap

        return set_project_judgment_cap(self._engine, project_id, cap_usd)

    def judgment_cap(self, project_id: str) -> dict[str, Any]:
        """Read the project's effective judgment budget cap (USD)."""
        from kompany.core.external_judgment import project_judgment_cap_usd

        if self._engine.projects.get(project_id) is None:
            raise ValueError(f"Unknown project {project_id!r}")
        return {
            "project_id": project_id,
            "cap_usd": project_judgment_cap_usd(self._engine, project_id),
        }

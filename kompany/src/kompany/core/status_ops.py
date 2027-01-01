"""Canonical company-status snapshot shared by all four interfaces.

Before 06-12-daemon-tick-loop PR2 each interface (CLI, REST, MCP
dispatch, SDK) hand-built its own ``kompany_status`` dict, which had
already drifted (only REST carried the virtual-time fields). This
module is now the single builder — interfaces call
:func:`build_status` and render, so parity is structural
(interfaces spec: same input → same observable result).

The dict is additive-only (Output Stability Rule): new keys are fine,
existing keys never change meaning or disappear.
"""

from __future__ import annotations

from typing import Any


def ticker_block(engine: Any) -> dict[str, Any]:
    """Ticker visibility block for status surfaces (PRD D5).

    Defensive against engine fakes without a ticker (interface tests):
    a missing ticker reports as not running with zeroed counters.
    """
    ticker = getattr(engine, "ticker", None)
    if ticker is None:
        return {
            "running": False,
            "last_tick_at": None,
            "tick_count": 0,
            "interval_seconds": 0,
        }
    return {
        "running": bool(ticker.running),
        "last_tick_at": ticker.last_tick_at,
        "tick_count": int(ticker.tick_count),
        "interval_seconds": int(ticker.tick_interval_seconds),
    }


def project_targets_block(engine: Any) -> dict[str, Any]:
    """Additive per-project target rows + explicit state.

    ``project_targets`` lists each configured project target evaluated on
    its OWN revenue scope and period (never company revenue). With no
    configured target the state is ``"no_project_target"``; an engine fake
    without a database reports the same state with an empty array.
    """
    db = getattr(engine, "db", None)
    targets: list[dict[str, Any]] = []
    if db is not None:
        try:
            from kompany.state.project_targets import list_evaluated_project_targets

            targets = list_evaluated_project_targets(db)
        except Exception:  # noqa: BLE001 — advisory; never break /status
            targets = []
    return {
        "project_targets": targets,
        "project_targets_state": "configured" if targets else "no_project_target",
    }


def project_target_fields(engine: Any, project_id: str) -> dict[str, Any]:
    """Per-project surfaces: ``revenue_target`` view + explicit state.

    Separate from the funding envelope (``target_amount`` / ``funded_amount``).
    Engine fakes without a database report ``no_project_target``.
    """
    db = getattr(engine, "db", None)
    if db is None:
        return {"revenue_target": None, "revenue_target_state": "no_project_target"}
    try:
        from kompany.state.project_targets import project_target_fields as _fields

        return _fields(db, project_id)
    except Exception:  # noqa: BLE001 — advisory; never break project reads
        return {"revenue_target": None, "revenue_target_state": "no_project_target"}


def build_status(engine: Any) -> dict[str, Any]:
    """Build the company status dict (``kompany status`` / ``GET /status``)."""
    from kompany.state import virtual_clock

    cfo = engine.registry.get("cfo")
    summary = cfo.get_summary()
    active = engine.projects.list_active()
    # Virtual clock fields default to 0 if the engine fake (in unit
    # tests) doesn't expose a db handle.
    try:
        vd_elapsed = virtual_clock.get_elapsed(engine.db)
        vd_budget = virtual_clock.get_budget(engine.db)
    except AttributeError:
        vd_elapsed = 0
        vd_budget = 0
    vd_remaining = max(0, vd_budget - vd_elapsed) if vd_budget > 0 else 0
    try:
        revenue = float(engine.ledger.total_sales_revenue())
    except AttributeError:  # engine fakes without a ledger
        revenue = 0.0
    try:
        from kompany.state.targets import get_targets

        revenue_target = float(get_targets(engine.db).revenue_target or 0.0)
    except Exception:  # noqa: BLE001 — engine fakes without a db
        revenue_target = 0.0
    from kompany.core.restart_needed import pending_text, status_on_disk

    try:
        elsewhere = status_on_disk(engine.settings.data_dir) is not None
    except Exception:  # noqa: BLE001 -- engine fakes without a data folder
        elsewhere = False
    return {
        # A backup was restored in this process, or in a running one: restart before anything else.
        "restart_required": pending_text() is not None or elsewhere,
        "company": engine.settings.company_name,
        "goal": engine.settings.company_goal,
        "time_horizon": engine.settings.company_time_horizon,
        "exclusions": engine.settings.company_exclusions,
        "stage": engine.settings.company_stage,
        "balance": summary["balance"],
        "total_income": summary["total_income"],
        "total_expenses": summary["total_expenses"],
        "total_ai_costs": abs(summary["total_ai_costs"]),
        "active_projects": len(active),
        # Sales revenue (#138), net of refunds, founder capital excluded;
        # counts toward the company revenue target.
        "sales_revenue": revenue,
        "revenue_target": revenue_target,
        "revenue_progress_pct": (
            round(revenue / revenue_target * 100, 1) if revenue_target else None
        ),
        # Per-project revenue targets (additive): each row counts only its
        # own project's in-period, source-scoped revenue. No combined company
        # percentage is used for project reporting.
        **project_targets_block(engine),
        # Virtual time (model D — 1 completed task = 1 virtual day).
        # The dashboard's days/burn surface this, not wall time, so a
        # paused Kompany doesn't lose runway and a productive team
        # doesn't get penalised by clock drift.
        "virtual_days_elapsed": vd_elapsed,
        "virtual_days_budget": vd_budget,
        "virtual_days_remaining": vd_remaining,
        # Daemon tick loop visibility (06-12 D5): the ticker joins the
        # existing status operation instead of growing a new one.
        "ticker": ticker_block(engine),
        # Running build vs repo HEAD (#26): the header shows "build abc1234
        # (+N)" when the process predates the checkout.
        "build": build_block(engine),
    }


def build_block(engine: Any | None = None) -> dict[str, Any]:
    try:
        from kompany.interfaces.api_parts.system import build_info

        return build_info(engine)
    except Exception:  # noqa: BLE001 — advisory; never break /status
        return {"version": "unknown", "commit": "unknown", "stale": False, "newer_commits": 0}


__all__ = [
    "build_status",
    "project_target_fields",
    "project_targets_block",
    "ticker_block",
]

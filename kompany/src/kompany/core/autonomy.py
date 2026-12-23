"""Autonomy gate — controls what needs approval."""

from __future__ import annotations

from fei2_agent_core import ApprovalThresholds, RiskTier, decide_approval

# Kompany's names for the core's risk tiers (ADR-0012). "master" is the founder
# deciding before anything happens; "ceo" proceeds on its own and the founder is
# told afterwards ("notify-after" in decision-governance). An unknown tier
# is treated as the most conservative one.
_APPROVAL_TIERS = {
    "auto": RiskTier.AUTO,
    "ceo": RiskTier.NOTIFY_AFTER,
    "master": RiskTier.APPROVE_BEFORE,
}
# Tool autonomy tiers (plugins.contract.AutonomyTier): only "auto" runs inline.
_TOOL_TIERS = {"auto": RiskTier.AUTO}


class AutonomyGate:
    """Checks whether a directive needs Master approval."""

    def __init__(self):
        self.thresholds = {
            "auto": 5.0,
            "ceo": 50.0,
        }

    def check(self, approval_tier: str, estimated_cost: float | None) -> bool:
        """Return True if the action can proceed without Master approval."""
        tier = _APPROVAL_TIERS.get(approval_tier, RiskTier.APPROVE_BEFORE)
        thresholds = ApprovalThresholds(
            auto_max_cost=self.thresholds["auto"],
            notify_max_cost=self.thresholds["ceo"],
        )
        return decide_approval(
            tier, estimated_cost=estimated_cost, thresholds=thresholds
        ).allowed

    def check_tool(
        self,
        side_effect: str,
        autonomy_tier: str,
        estimated_cost_usd: float = 0.0,
        configured_auto: bool = False,
    ) -> bool:
        """Return True if a Tool call may execute inline without approval.

        Universal action pipeline (#4): only read-only, zero-cost,
        AUTO-tier tools run inline. PAID hard gate: a SPEND tool or any
        real cost NEVER auto-executes — ``configured_auto`` (e.g. a
        tool_authorization policy set to auto) cannot override it.
        """
        paid = side_effect == "spend" or (estimated_cost_usd or 0.0) > 0
        # v1: side-effecting tools always go through the approval queue.
        # Founder-tunable auto-approve rules come later (#4).
        tier = (
            _TOOL_TIERS.get(autonomy_tier, RiskTier.APPROVE_BEFORE)
            if side_effect == "read"
            else RiskTier.APPROVE_BEFORE
        )
        # A tool's cost is already ruled out above (``paid``), so the tier's
        # cost limit never applies here.
        return decide_approval(
            tier,
            estimated_cost=0,
            thresholds=ApprovalThresholds(auto_max_cost=0, notify_max_cost=0),
            paid=paid,
        ).allowed

    def check_rules(
        self,
        rules: dict | None,
        *,
        tool_name: str,
        side_effect: str = "read",
        estimated_cost_usd: float = 0.0,
        description: str = "",
    ) -> str | None:
        """Founder hard-rule gate (#6) — execution-time enforcement.

        Returns a founder-readable refusal reason (excluded capability /
        per-action budget cap exceeded / forbidden paid category), or
        ``None`` when the action passes. Deterministic — consulted by
        both the inline ``execute_tool`` path and ``propose_action``.
        """
        from kompany.core.founder_config import check_tool_rules

        return check_tool_rules(
            rules,
            tool_name=tool_name,
            side_effect=side_effect,
            estimated_cost_usd=estimated_cost_usd,
            description=description,
        )

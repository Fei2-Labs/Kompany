"""DesignerAgent — visual design, UI/UX review, and brand consistency."""

from __future__ import annotations

from kompany.agents.base import BaseAgent


class DesignerAgent(BaseAgent):
    """Handles visual design, UI/UX review, and brand consistency checks."""

    role = "designer"
    display_name = "Designer"
    model_tier = "primary"
    squad = "product"

    def system_prompt(self) -> str:
        ctx = self.soul_context()
        base = (
            "You are a Designer Agent. You create and review visual design, "
            "UI/UX flows, and brand consistency for product work. "
            "Ground every choice in usability, hierarchy, and the brand system. "
            "Explain design trade-offs clearly and flag inconsistencies with "
            "specific, actionable fixes."
        )
        return f"{base}\n\n{ctx}" if ctx else base

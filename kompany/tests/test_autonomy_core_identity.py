"""AutonomyGate now delegates to the core's approval policy; its answers must not change.

``_Legacy`` is the pre-extraction implementation, kept verbatim as the reference.
Every combination of tier, cost, tool category and threshold setting goes through
both and must agree.
"""

from __future__ import annotations

import itertools

import pytest

from kompany.core.autonomy import AutonomyGate

NAN = float("nan")
INF = float("inf")


class _Legacy:
    def __init__(self):
        self.thresholds = {"auto": 5.0, "ceo": 50.0}

    def check(self, approval_tier, estimated_cost):
        if approval_tier == "master":
            return False
        if approval_tier == "auto":
            cost = estimated_cost or 0
            return cost <= self.thresholds["auto"]
        if approval_tier == "ceo":
            cost = estimated_cost or 0
            return cost <= self.thresholds["ceo"]
        return False

    def check_tool(self, side_effect, autonomy_tier, estimated_cost_usd=0.0, configured_auto=False):
        if side_effect == "spend" or (estimated_cost_usd or 0.0) > 0:
            return False
        if side_effect != "read":
            return False
        return autonomy_tier == "auto"


APPROVAL_TIERS = ["auto", "ceo", "master", "unknown", "", "AUTO", None]
COSTS = [None, 0, 0.0, -1.0, 0.01, 4.99, 5, 5.0, 5.01, 49.99, 50, 50.0, 50.01, 100.0, 1e9, INF, NAN]
THRESHOLDS = [
    {"auto": 5.0, "ceo": 50.0},
    {"auto": 0.0, "ceo": 0.0},
    {"auto": 100.0, "ceo": 10.0},
    {"auto": 5, "ceo": 100},
]
SIDE_EFFECTS = ["read", "write_local", "external_action", "spend", "unknown", ""]
TOOL_TIERS = ["auto", "approval", "human_only", "unknown", "", None]
TOOL_COSTS = [None, 0, 0.0, 0.01, 5.0, 1e9, -1.0, INF, NAN]


@pytest.mark.parametrize("thresholds", THRESHOLDS, ids=lambda t: f"auto{t['auto']}-ceo{t['ceo']}")
def test_check_matches_the_legacy_gate(thresholds):
    new, old = AutonomyGate(), _Legacy()
    new.thresholds, old.thresholds = dict(thresholds), dict(thresholds)
    for tier, cost in itertools.product(APPROVAL_TIERS, COSTS):
        assert new.check(tier, cost) is old.check(tier, cost), (tier, cost)


def test_check_tool_matches_the_legacy_gate():
    new, old = AutonomyGate(), _Legacy()
    for side_effect, tier, cost, configured in itertools.product(
        SIDE_EFFECTS, TOOL_TIERS, TOOL_COSTS, [False, True]
    ):
        args = (side_effect, tier, cost, configured)
        assert new.check_tool(*args) is old.check_tool(*args), args
        assert new.check_tool(side_effect, tier, estimated_cost_usd=cost, configured_auto=configured) is (
            old.check_tool(side_effect, tier, estimated_cost_usd=cost, configured_auto=configured)
        )
    assert new.check_tool("read", "auto") is old.check_tool("read", "auto") is True


def test_the_gate_keeps_its_public_surface():
    gate = AutonomyGate()
    assert gate.thresholds == {"auto": 5.0, "ceo": 50.0}
    for name in ("check", "check_tool", "check_rules"):
        assert callable(getattr(gate, name))

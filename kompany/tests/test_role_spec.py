"""Souls -> ``fei2_agent_core.RoleSpec`` (ADR-0012 phase 3, step 1).

The conversion is a pure view: no database, no engine, no LLM, and it never
changes what an agent does.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fei2_agent_core import RoleSpec

from kompany.agents.base import _SOULS_DIR, load_soul
from kompany.agents.registry import AgentRegistry
from kompany.agents.role_spec import role_spec_for_agent_soul, role_spec_from_soul
from kompany.agents.soul_agent import SoulAgent
from kompany.plugins import loader
from kompany.plugins.contract import AgentSoul

CORE_C_LEVEL = sorted(p.stem for p in _SOULS_DIR.glob("*.yaml"))
CORE_SUBAGENTS = ["analyst", "builder", "designer", "procurement", "researcher", "writer"]
CORE_ROLES = CORE_C_LEVEL + CORE_SUBAGENTS

PRO_SOUL_YAML = """
role: saas_compliance_officer
display_name: SaaS Compliance Officer
tier: c_level
squad: governance
model_tier: primary
mission: >
  Keep every release inside PCI scope
  and SOC2 audit readiness.
personality:
  tone: cautious
debate_behavior:
  participates: true
allowed_tools:
  - stripe.*
  - "!*.spend"
"""


def _registry() -> AgentRegistry:
    return AgentRegistry(llm=MagicMock(), settings=MagicMock(), ledger=MagicMock())


def test_core_has_the_seventeen_expected_roles():
    assert len(CORE_C_LEVEL) == 11 and len(CORE_ROLES) == 17


@pytest.mark.parametrize("role", CORE_ROLES)
def test_every_packaged_agent_converts(role):
    agent = _registry().get(role)
    spec = agent.role_spec

    assert isinstance(spec, RoleSpec)
    assert spec.id == agent.role == role
    assert spec.title == agent.display_name
    # Core souls carry no mission key; the class docstring supplies it.
    assert spec.mission and "\n" not in spec.mission


@pytest.mark.parametrize("role", CORE_C_LEVEL)
def test_every_packaged_soul_yaml_converts_without_an_agent(role):
    soul = load_soul(role)

    spec = role_spec_from_soul(soul)

    assert (spec.id, spec.title) == (soul["role"], soul["display_name"])
    assert spec.mission == ""


def test_conversion_is_pure():
    llm, ledger = MagicMock(), MagicMock()
    agent = AgentRegistry(llm=llm, settings=MagicMock(), ledger=ledger).get("cfo")
    before = dict(agent.soul)

    assert agent.role_spec == agent.role_spec

    assert agent.soul == before
    assert llm.mock_calls == [] and ledger.mock_calls == []


def _pro_soul(tmp_path: Path, yaml_text: str = PRO_SOUL_YAML) -> AgentSoul:
    path = tmp_path / "soul.yaml"
    path.write_text(yaml_text.strip())

    class ProSoul(AgentSoul):
        role = "saas_compliance_officer"
        display_name = "SaaS Compliance Officer"
        tier = "c_level"
        squad = "governance"
        soul_yaml = path

    return ProSoul()


def test_pro_soul_registered_via_entry_point_converts(monkeypatch, tmp_path):
    soul_cls = type(_pro_soul(tmp_path))

    class FakeEntryPoint:
        name = "saas_compliance_officer"

        def load(self):
            return soul_cls

    monkeypatch.setattr(
        loader, "entry_points", lambda group: [FakeEntryPoint()] if group == "kompany.souls" else []
    )
    discovered = loader.discover(include_workspace=False)["soul"]
    assert len(discovered) == 1

    spec = role_spec_for_agent_soul(discovered[0])

    assert spec == RoleSpec(
        id="saas_compliance_officer",
        title="SaaS Compliance Officer",
        mission="Keep every release inside PCI scope and SOC2 audit readiness.",
    )


def test_soul_agent_exposes_the_same_spec_and_keeps_its_tool_allowlist(tmp_path):
    soul = _pro_soul(tmp_path)

    agent = SoulAgent(soul, llm=MagicMock(), settings=MagicMock())

    assert agent.role_spec == role_spec_for_agent_soul(soul)
    # RoleSpec has no capability field; enforcement stays on the soul side.
    assert agent.allowed_tools == ("stripe.*", "!*.spend")


def test_description_is_a_mission_fallback_and_mission_wins(tmp_path):
    only_description = "role: r\ndisplay_name: R\ndescription: Does R things.\n"
    both = only_description + "mission: The real mission.\n"

    assert role_spec_for_agent_soul(_pro_soul(tmp_path, only_description)).mission == "Does R things."
    assert role_spec_for_agent_soul(_pro_soul(tmp_path, both)).mission == "The real mission."


def test_pro_soul_without_yaml_falls_back_to_plugin_attributes():
    class Bare(AgentSoul):
        role = "bare_role"
        display_name = "Bare Role"

    assert role_spec_for_agent_soul(Bare()) == RoleSpec(id="bare_role", title="Bare Role")


def test_a_soul_without_a_role_id_is_rejected():
    with pytest.raises(ValueError):
        role_spec_from_soul({})

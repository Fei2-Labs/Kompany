"""Map Kompany souls onto the shared core's :class:`~fei2_agent_core.RoleSpec`.

ADR-0012 phase 3: a soul (Core YAML, a Core subagent class, or a Pro /
community ``AgentSoul`` loaded through the ``kompany.souls`` entry point)
describes a *role*; the core's ``RoleSpec`` is the product-neutral part of
that description — ``id``, ``title`` and a one-line ``mission``.

Everything else in a soul is Kompany-specific and deliberately has no
``RoleSpec`` counterpart: ``tier``, ``squad``, ``model_tier``, ``personality``,
``traits``, ``debate_behavior``, ``catchphrases`` and ``allowed_tools``. They
stay on the soul / agent where they are today.

``allowed_tools`` in particular is NOT carried by ``RoleSpec`` (it has no
capability field, and Keel's role files declare none, so the ADR admission rule
does not justify one). Enforcement stays exactly where it is: the declared
globs are exposed by ``SoulAgent.allowed_tools`` and applied at
WorkflowRunner / tool-invocation time.

Everything here is pure: no database, no engine, no LLM.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from fei2_agent_core import RoleSpec

if TYPE_CHECKING:
    from kompany.plugins.contract import AgentSoul

# Soul keys, in precedence order, that may carry the one-line role statement.
# Core souls declare neither (their YAML is frozen); Pro / community souls may.
_MISSION_KEYS = ("mission", "description")


def _one_line(text: Any) -> str:
    return " ".join(text.split()) if isinstance(text, str) else ""


def docstring_summary(obj: Any) -> str:
    """First paragraph of ``obj``'s docstring as one line ('' when there is none)."""
    doc = getattr(obj, "__doc__", None) or ""
    return _one_line(doc.strip().split("\n\n", 1)[0])


def role_spec_from_soul(
    soul: Mapping[str, Any],
    *,
    role: str = "",
    title: str = "",
    mission: str = "",
) -> RoleSpec:
    """Convert loaded soul data (a YAML mapping) into a ``RoleSpec``.

    ``role`` / ``title`` / ``mission`` are fallbacks for when the soul data does
    not carry the value itself (e.g. a Core subagent that has no YAML, whose
    identity lives on its class). The soul data wins when both are present.

    Raises ``ValueError`` (from ``RoleSpec``) if no role id can be determined.
    """
    role_id = soul.get("role") or role
    return RoleSpec(
        id=role_id,
        title=soul.get("display_name") or title or role_id,
        mission=next(
            (line for key in _MISSION_KEYS if (line := _one_line(soul.get(key)))),
            _one_line(mission),
        ),
    )


def role_spec_for_agent_soul(soul: AgentSoul) -> RoleSpec:
    """Convert a Pro / community ``AgentSoul`` plugin into a ``RoleSpec``.

    Reads the soul's YAML (when ``soul_yaml`` is set) with the same loader the
    runtime uses, falling back to the plugin's own ``role`` / ``display_name``.
    """
    if getattr(soul, "soul_yaml", None):
        from kompany.agents.soul_agent import _load_yaml

        data: Mapping[str, Any] = _load_yaml(soul.soul_yaml)
    else:
        data = {}
    return role_spec_from_soul(
        data,
        role=getattr(soul, "role", ""),
        title=getattr(soul, "display_name", ""),
    )

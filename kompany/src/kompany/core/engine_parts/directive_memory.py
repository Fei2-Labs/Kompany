"""Founder directives that explicitly say "save this to memory" (#151).

The CEO chat loop had a ``remember`` tool, but it only ever wrote to the CEO's
own memory and nothing told the model to use it, and the non-agentic handlers
had no memory tool at all. So "CEO 记忆: ... CMO 记忆: ... 请记入记忆" produced a
plan and zero ``agent_memories`` rows.

This is a structured pre-step that runs for every directive, whichever route
handles it afterwards:

1. A cheap intent gate decides whether the directive explicitly asks for
   memory writes at all (no match -> no LLM call, no cost).
2. The CEO extracts the explicitly stated rules per role (structured output),
   or, if no LLM extraction is available, a deterministic parser reads
   ``<ROLE> 记忆: 1. ... 2. ...`` sections.
3. Rules are written verbatim to ``agent_memories`` for the named, known roles.
   Nothing the founder did not state is stored.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

__all__ = [
    "DirectiveMemoryMixin",
    "MemoryInstruction",
    "MemoryInstructions",
    "has_memory_intent",
    "parse_memory_sections",
]

MEMORY_CATEGORY = "founder_rule"

# Explicit "write this to memory" phrasing only. A bare "memory" mention
# (e.g. "what is in the CEO's memory?") must not trigger writes.
_INTENT_RE = re.compile(
    r"记入[^。\n]{0,12}记忆"
    r"|写入[^。\n]{0,12}记忆"
    r"|存入[^。\n]{0,12}记忆"
    r"|记忆更新"
    r"|记住"
    r"|(?:save|store|write|add|commit)\b[^.\n]{0,40}\bmemor(?:y|ies)\b"
    r"|\bremember\s+(?:that|this|these|the following)\b"
    r"|\bmemory\s+update\b",
    re.IGNORECASE,
)

_SECTION_RE = re.compile(
    r"(?P<role>[A-Za-z][A-Za-z_]{1,24})\s*(?:记忆|memory|memories)"
    r"\s*(?:更新|update)?\s*[:：]",
    re.IGNORECASE,
)
_ITEM_SPLIT_RE = re.compile(r"(?:(?<=\s)|^)\d{1,2}\s*[.、)）](?![\d])\s*")


class MemoryInstruction(BaseModel):
    role: str = Field(description="Agent role id the rule is addressed to, e.g. ceo, cmo.")
    content: str = Field(description="The rule, copied from the founder's words.")


class MemoryInstructions(BaseModel):
    items: list[MemoryInstruction] = Field(default_factory=list)


def has_memory_intent(text: str) -> bool:
    """True when the directive explicitly asks to persist something to memory."""
    return bool(text and _INTENT_RE.search(text))


def parse_memory_sections(text: str, known_roles: set[str]) -> list[tuple[str, str]]:
    """Deterministic fallback: read ``<ROLE> 记忆: 1. a 2. b`` sections.

    Only sections headed by a known role are used; items are copied verbatim.
    """
    headers = [
        m for m in _SECTION_RE.finditer(text)
        if m.group("role").lower() in known_roles
    ]
    out: list[tuple[str, str]] = []
    for i, m in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        body = text[m.end():end]
        parts = [p.strip(" \t\r\n;；") for p in _ITEM_SPLIT_RE.split(body)]
        items = [p for p in parts if p]
        role = m.group("role").lower()
        out.extend((role, item) for item in items)
    return out


class DirectiveMemoryMixin:
    def _known_memory_roles(self) -> set[str]:
        from kompany.agents.registry import _CAPABILITY_DESCRIPTORS

        return set(_CAPABILITY_DESCRIPTORS)

    def _persist_directive_memories(self, directive, ceo) -> dict[str, Any]:
        """Write explicitly requested per-role memories. Never raises."""
        summary: dict[str, Any] = {"saved": {}, "skipped": 0}
        text = directive.raw_input or ""
        if not has_memory_intent(text):
            return summary
        try:
            roles = self._known_memory_roles()
            pairs: list[tuple[str, str]] = []
            extractor = getattr(ceo, "extract_memory_instructions", None)
            if callable(extractor):
                try:
                    pairs = [
                        (i.role.strip().lower(), i.content.strip())
                        for i in extractor(
                            text, sorted(roles), directive_id=directive.id
                        )
                    ]
                except Exception:  # noqa: BLE001 — fall back to the parser
                    pairs = []
            if not pairs:
                pairs = parse_memory_sections(text, roles)

            for role, content in pairs:
                if role not in roles or not content:
                    summary["skipped"] += 1
                    continue
                exists = self.db.execute(
                    "SELECT 1 FROM agent_memories "
                    "WHERE agent_role = ? AND content = ? LIMIT 1",
                    (role, content),
                ).fetchone()
                if exists:
                    summary["skipped"] += 1
                    continue
                self.memory.remember(
                    role,
                    content,
                    category=MEMORY_CATEGORY,
                    directive_id=directive.id,
                )
                summary["saved"][role] = summary["saved"].get(role, 0) + 1
            if summary["saved"]:
                self.audit.record(
                    "directive.memory_saved",
                    "Saved founder-specified rules to agent memory",
                    detail={"saved": summary["saved"]},
                    directive_id=directive.id,
                )
        except Exception as exc:  # noqa: BLE001 — never block the directive
            self.audit.record(
                "directive.memory_save_failed",
                "Could not save founder-specified memory rules",
                detail={"error": f"{type(exc).__name__}: {exc}"},
                directive_id=directive.id,
            )
        return summary

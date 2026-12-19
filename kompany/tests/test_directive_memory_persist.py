"""Tests for directive → memory persistence (issue #151).

When a directive explicitly says "记入记忆" / "save to memory", the engine
must write the content to ``agent_memories`` — not just acknowledge in text.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kompany.core.directive import Directive
from kompany.core.engine_parts.directive_flow import (
    _MEMORY_SAVE_RE,
    _extract_memory_items,
    DirectiveProcessingMixin,
)
from kompany.state.database import Database
from kompany.state.memory import AgentMemory


# ---------------------------------------------------------------------------
# Pattern detection
# ---------------------------------------------------------------------------


class TestMemorySavePatternDetection:
    """``_MEMORY_SAVE_RE`` must match memory-save intent."""

    @pytest.mark.parametrize(
        "text",
        [
            "把以下规则记入 CEO 记忆：测试规则 XYZ",
            "记入记忆：这是一条测试",
            "请记住以下内容",
            "保存到记忆：重要决策",
            "写入记忆：项目规则",
            "记忆更新指令：关键决策",
            "记入各角色的记忆",
            "Save to memory: test rule",
            "Remember this rule for later",
            "Persist into memory: important",
            "Store in memory: guideline",
            "Write to memory: configuration",
        ],
    )
    def test_matches_memory_save_patterns(self, text):
        assert _MEMORY_SAVE_RE.search(text) is not None

    @pytest.mark.parametrize(
        "text",
        [
            "What is our current balance?",
            "Create a revenue plan",
            "Tell me about project memories",
            "Review the project status",
            "Delete the old records",
        ],
    )
    def test_does_not_match_non_memory_directives(self, text):
        assert _MEMORY_SAVE_RE.search(text) is None


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


class TestExtractMemoryItems:
    """``_extract_memory_items`` parses role-specific and fallback cases."""

    def test_single_role_chinese(self):
        items = _extract_memory_items("把以下规则记入 CEO 记忆：测试规则 XYZ")
        assert len(items) == 1
        assert items[0] == ("ceo", "测试规则 XYZ")

    def test_multiple_roles(self):
        text = (
            "记忆更新指令：请记入各角色的记忆。"
            "CEO 记忆：规则 A "
            "CMO 记忆：规则 B"
        )
        items = _extract_memory_items(text)
        assert len(items) == 2
        roles = {r for r, _ in items}
        assert roles == {"ceo", "cmo"}

    def test_fallback_to_ceo_when_no_role_marker(self):
        text = "记住这条规则：总是做测试"
        items = _extract_memory_items(text)
        assert len(items) == 1
        assert items[0][0] == "ceo"
        assert items[0][1] == text

    def test_english_role_marker(self):
        items = _extract_memory_items("CEO memory: always test before deploy")
        assert len(items) == 1
        assert items[0][0] == "ceo"
        assert "always test" in items[0][1]

    def test_colon_variants(self):
        # Full-width colon (Chinese)
        items = _extract_memory_items("CEO 记忆：全角冒号内容")
        assert items[0][1] == "全角冒号内容"
        # Half-width colon
        items = _extract_memory_items("CEO 记忆:半角冒号内容")
        assert items[0][1] == "半角冒号内容"

    def test_empty_content_after_role_skipped(self):
        # Role marker with nothing after it → no item for that role.
        items = _extract_memory_items("CEO 记忆：")
        # Falls back to full text under CEO since no content was extracted.
        assert len(items) == 1
        assert items[0][0] == "ceo"


# ---------------------------------------------------------------------------
# Integration: _persist_directive_memories
# ---------------------------------------------------------------------------


class _FakeAudit:
    """Collects audit records for assertions."""

    def __init__(self):
        self.records: list[dict] = []

    def record(self, event_type, description, detail=None, **kwargs):
        self.records.append(
            {"event_type": event_type, "description": description,
             "detail": detail, **kwargs}
        )


def _make_mixin(tmp_path: Path):
    """Return a ``DirectiveProcessingMixin`` with real db + memory."""
    db = Database(tmp_path)
    memory = AgentMemory(db)
    audit = _FakeAudit()

    mixin = DirectiveProcessingMixin.__new__(DirectiveProcessingMixin)
    mixin.db = db
    mixin.memory = memory
    mixin.audit = audit
    return mixin, memory, audit


class TestPersistDirectiveMemories:
    """``_persist_directive_memories`` writes to ``agent_memories``."""

    def test_writes_memory_for_matching_directive(self, tmp_path):
        mixin, memory, audit = _make_mixin(tmp_path)
        text = "把以下规则记入 CEO 记忆：测试规则 XYZ"
        directive = Directive(raw_input=text)

        ids = mixin._persist_directive_memories(text, directive)

        assert len(ids) == 1
        rows = memory.recall("ceo")
        assert len(rows) == 1
        assert "测试规则 XYZ" in rows[0]["content"]
        assert rows[0]["category"] == "directive"
        assert rows[0]["directive_id"] == directive.id

    def test_audit_event_emitted(self, tmp_path):
        mixin, memory, audit = _make_mixin(tmp_path)
        text = "记入 CEO 记忆：审计测试"
        directive = Directive(raw_input=text)

        mixin._persist_directive_memories(text, directive)

        types = [r["event_type"] for r in audit.records]
        assert "directive.memories_persisted" in types

    def test_skips_non_matching_directive(self, tmp_path):
        mixin, memory, _ = _make_mixin(tmp_path)
        directive = Directive(raw_input="What is our balance?")

        ids = mixin._persist_directive_memories("What is our balance?", directive)

        assert ids == []
        assert memory.count("ceo") == 0

    def test_skips_when_agentic_path_already_wrote(self, tmp_path):
        mixin, memory, _ = _make_mixin(tmp_path)
        directive = Directive(raw_input="记入 CEO 记忆：已经保存的规则")

        # Simulate the agentic chat path having already persisted a memory.
        memory.remember("ceo", "已经保存的规则", directive_id=directive.id)

        ids = mixin._persist_directive_memories(directive.raw_input, directive)

        assert ids == []
        assert memory.count("ceo") == 1  # no duplicate

    def test_writes_multiple_role_memories(self, tmp_path):
        mixin, memory, _ = _make_mixin(tmp_path)
        text = "记入各角色记忆。CEO 记忆：规则A CMO 记忆：规则B"
        directive = Directive(raw_input=text)

        ids = mixin._persist_directive_memories(text, directive)

        assert len(ids) == 2
        assert memory.count("ceo") == 1
        assert memory.count("cmo") == 1
        ceo_rows = memory.recall("ceo")
        assert "规则A" in ceo_rows[0]["content"]

    def test_returns_empty_when_memory_store_missing(self, tmp_path):
        mixin, _, _ = _make_mixin(tmp_path)
        mixin.memory = None  # simulate missing store
        directive = Directive(raw_input="记入 CEO 记忆：no store")

        ids = mixin._persist_directive_memories(directive.raw_input, directive)
        assert ids == []

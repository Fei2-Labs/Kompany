"""Directives that explicitly ask to save rules to memory persist them (#151)."""

from __future__ import annotations

from kompany.agents.ceo import DirectiveClassification
from kompany.core.engine_parts.directive_memory import (
    MemoryInstruction,
    has_memory_intent,
    parse_memory_sections,
)

from tests.test_engine_channel import _build_engine, _install_ceo

DIRECTIVE = (
    "记忆更新指令：以下是关键决策，请记入各角色的记忆。"
    "CEO 记忆：1. 创始人核心指令：全自动找到商机并赚钱 "
    "2. 重大支出必须先请示创始人 "
    "CMO 记忆：1. 只在工作日白天发 LinkedIn 2. 不许编造客户案例"
)


def _classification():
    return DirectiveClassification(
        directive_type="operational", reasoning="r", primary_squad="strategy",
        approval_tier="auto", route="answer",
    )


def _rows(engine, role):
    return [
        r["content"] for r in engine.db.execute(
            "SELECT content FROM agent_memories WHERE agent_role = ? ORDER BY id",
            (role,),
        ).fetchall()
    ]


def test_intent_gate():
    assert has_memory_intent("请记入CEO记忆")
    assert has_memory_intent("Please save these rules to memory")
    assert has_memory_intent("记住：不要周末发帖")
    assert not has_memory_intent("What is in the CEO's memory?")
    assert not has_memory_intent("我们现在余额多少？")


def test_directive_writes_memories_for_named_roles_via_llm_extraction(tmp_path, monkeypatch):
    engine = _build_engine(tmp_path, monkeypatch)
    fake = _install_ceo(engine, [_classification()])
    fake.extract_memory_instructions = lambda text, roles, directive_id=None: [
        MemoryInstruction(role="ceo", content="创始人核心指令：全自动找到商机并赚钱"),
        MemoryInstruction(role="cmo", content="只在工作日白天发 LinkedIn"),
        MemoryInstruction(role="not_a_role", content="ignored"),
    ]
    before = _rows(engine, "ceo")

    result = engine.process_directive(DIRECTIVE)

    assert result.status == "completed"
    assert _rows(engine, "ceo") == before + ["创始人核心指令：全自动找到商机并赚钱"]
    assert _rows(engine, "cmo") == ["只在工作日白天发 LinkedIn"]
    assert _rows(engine, "not_a_role") == []
    row = engine.db.execute(
        "SELECT directive_id, category FROM agent_memories WHERE agent_role='cmo'"
    ).fetchone()
    assert row["directive_id"] == result.directive.id
    assert row["category"] == "founder_rule"


def test_directive_memories_fall_back_to_section_parser(tmp_path, monkeypatch):
    engine = _build_engine(tmp_path, monkeypatch)
    _install_ceo(engine, [_classification()])  # fake CEO has no extractor

    engine.process_directive(DIRECTIVE)

    assert _rows(engine, "ceo") == [
        "创始人核心指令：全自动找到商机并赚钱",
        "重大支出必须先请示创始人",
    ]
    assert _rows(engine, "cmo") == ["只在工作日白天发 LinkedIn", "不许编造客户案例"]
    # Memories are what `kompany memories <role>` and later sessions read.
    assert "重大支出必须先请示创始人" in engine.memory.recall_text("ceo", limit=5)


def test_no_memory_intent_writes_nothing(tmp_path, monkeypatch):
    engine = _build_engine(tmp_path, monkeypatch)
    fake = _install_ceo(engine, [_classification()])
    fake.extract_memory_instructions = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("extractor must not run without memory intent")
    )
    before = engine.db.execute("SELECT COUNT(*) c FROM agent_memories").fetchone()["c"]

    engine.process_directive("CEO 记忆：这不是保存指令，只是在问余额")

    assert engine.db.execute("SELECT COUNT(*) c FROM agent_memories").fetchone()["c"] == before


def test_resending_same_directive_does_not_duplicate(tmp_path, monkeypatch):
    engine = _build_engine(tmp_path, monkeypatch)
    _install_ceo(engine, [_classification(), _classification()])
    engine.process_directive(DIRECTIVE)
    engine.process_directive(DIRECTIVE)
    assert len(_rows(engine, "cmo")) == 2


def test_parse_sections_ignores_unknown_roles():
    out = parse_memory_sections("Foo 记忆：1. x CEO memory: 1. y", {"ceo", "cmo"})
    assert out == [("ceo", "y")]


def test_remember_tool_can_target_another_role(tmp_path, monkeypatch):
    from kompany.core.agent_tools.base import ToolContext
    from kompany.core.agent_tools.memory_tools import remember_tool

    engine = _build_engine(tmp_path, monkeypatch)
    ctx = ToolContext(workspace=None, settings=engine.settings, engine=engine, extra={})
    tool = remember_tool()
    assert "cmo" in tool.func({"note": "no weekend posts", "role": "cmo"}, ctx)
    assert "ERROR" in tool.func({"note": "x", "role": "nobody"}, ctx)
    assert "already saved" in tool.func({"note": "no weekend posts", "role": "cmo"}, ctx)
    assert _rows(engine, "cmo") == ["no weekend posts"]
    assert _rows(engine, "nobody") == []

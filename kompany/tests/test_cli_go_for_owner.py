"""Command line GO for a waiting session names who gives it for the founder.

B7 on the command line: ``kompany directive GO --session <id>`` is refused
without ``--as`` and ``--owner-words-file`` and goes through with both.
Abandoning a session needs neither.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from kompany.core.directive import Directive, DirectiveResult
from kompany.core.engine import KompanyEngine
from kompany.interfaces.cli import app
from kompany.state.models import SessionStatus
from tests.approval_cards import audit_rows

runner = CliRunner()


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


@pytest.fixture
def dispatched(monkeypatch):
    calls: list[str] = []

    def fake_dispatch(self, session_id, raw_input, classification):
        calls.append(session_id)
        self.channel.update_session_state(session_id, SessionStatus.DISPATCHED)
        return DirectiveResult(
            directive=Directive(raw_input=raw_input), status="completed", message="done",
            session_id=session_id, agents_used=[], total_ai_cost=0.0,
        )

    monkeypatch.setattr(KompanyEngine, "_dispatch_gated", fake_dispatch)
    return calls


def _gated(engine):
    from kompany.agents.ceo import DirectiveClassification

    session = engine.channel.create_session()
    engine.channel.update_session_state(session.id, SessionStatus.GATED)
    engine._stash_gated_directive(session.id, Directive(raw_input="publish"), DirectiveClassification(
        directive_type="operational", reasoning="example", primary_squad="strategy",
        approval_tier="master", estimated_cost_eur=0.0, route="execute",
    ))
    return session.id


@pytest.fixture
def words(tmp_path):
    path = tmp_path / "owner-words.txt"
    path.write_text("Go ahead with the example page. (made-up text)", encoding="utf-8")
    return str(path)


def test_cli_go_without_the_founder_is_refused(engine, dispatched):
    sid = _gated(engine)
    result = runner.invoke(app, ["directive", "GO", "--session", sid, "--json"])
    assert '"refused"' in result.output, result.output
    assert dispatched == []
    assert engine.channel.get_session(sid).state == SessionStatus.GATED
    assert any(d.get("action") == "session_go" and d.get("entrance") == "cli"
               for d in audit_rows(engine, "approval.refused"))


def test_cli_go_for_the_founder_goes_through(engine, dispatched, words):
    sid = _gated(engine)
    result = runner.invoke(app, ["directive", "GO", "--session", sid, "--json",
                                 "--as", "ceo", "--owner-words-file", words])
    assert result.exit_code == 0, result.output
    assert dispatched == [sid]


def test_cli_abandon_needs_nothing(engine, dispatched):
    sid = _gated(engine)
    result = runner.invoke(app, ["directive", "abandon", "--session", sid, "--json"])
    assert result.exit_code == 0, result.output
    assert dispatched == []
    assert engine.channel.get_session(sid).state == SessionStatus.ABANDONED


@pytest.mark.parametrize("reply", ["go", "g", "yes", "y", "GO", " Yes "])
def test_every_spelling_is_checked(engine, dispatched, reply):
    sid = _gated(engine)
    result = runner.invoke(app, ["directive", reply, "--session", sid, "--json"])
    assert '"refused"' in result.output, result.output
    assert dispatched == []


def test_a_proposed_session_is_checked_too(engine, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(KompanyEngine, "_dispatch_proposed",
                        lambda self, sid, text: calls.append(sid))
    session = engine.channel.create_session()
    engine.channel.update_session_state(session.id, SessionStatus.PROPOSED)
    engine._stash_proposal_directive(session.id, "Publish the example page.")
    result = runner.invoke(app, ["directive", "go", "--session", session.id, "--json"])
    assert '"refused"' in result.output, result.output
    assert calls == []
    assert engine.channel.get_session(session.id).state == SessionStatus.PROPOSED


def test_the_interactive_prompt_is_checked(engine, dispatched, monkeypatch):
    sid = _gated(engine)
    held = DirectiveResult(directive=Directive(raw_input="launch"), status="gated", message="held",
                           session_id=sid, agents_used=[], total_ai_cost=0.0)
    monkeypatch.setattr(KompanyEngine, "process_directive", lambda self, *a, **k: held)
    result = runner.invoke(app, ["directive", "launch", "--interactive"], input="go\n")
    assert "refused" in result.output.lower(), result.output
    assert dispatched == []
    assert engine.channel.get_session(sid).state == SessionStatus.GATED


def test_the_audit_names_session_directive_role_and_words(engine, dispatched, words):
    sid = _gated(engine)
    runner.invoke(app, ["directive", "yes", "--session", sid, "--json",
                        "--as", "ceo", "--owner-words-file", words])
    row = audit_rows(engine, "channel.go")[-1]
    assert row["session_id"] == sid
    assert row["held_directive"] == "publish"
    assert row["by"] == "ceo" and row["on_behalf_of"] == "master" and row["signed"] is False
    assert "example page" in row["owner_words"]

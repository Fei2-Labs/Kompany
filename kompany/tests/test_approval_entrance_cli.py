"""Command line approval: refused unless it names who approves for the founder.

B1: ``kompany approve <id>`` and ``kompany approval approve <id>`` refuse
every card type, point to the dashboard, keep the card pending and write an
audit row.
B5: with ``--as <role> --owner-words-file <file>`` the approval goes through
and is recorded as that role for the founder, verbal and unsigned. Missing
either part, it is refused.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from kompany.core.engine import KompanyEngine
from kompany.interfaces.cli import app
from kompany.state.models import Project, ProjectType
from tests.approval_cards import CARD_TYPES, approved_for, file_card, refused_for, status

runner = CliRunner()
WORDS = "Yes, book the example invoice from example.com. (made-up text)"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


@pytest.fixture
def words(tmp_path):
    path = tmp_path / "owner-words.txt"
    path.write_text(WORDS + "\n", encoding="utf-8")
    return str(path)


COMMANDS = (["approve"], ["approval", "approve"])


@pytest.mark.parametrize("cmd", COMMANDS)
def test_plain_cli_approval_is_refused_for_every_card(engine, cmd):
    for kind in CARD_TYPES:
        aid = file_card(engine, kind)
        result = runner.invoke(app, [*cmd, aid])
        assert result.exit_code != 0, (kind, result.output)
        assert "dashboard" in result.output.lower(), result.output
        assert status(engine, aid) == "pending", kind
        assert refused_for(engine, aid)[0]["entrance"] == "cli", kind
        assert approved_for(engine, aid) == []


@pytest.mark.parametrize("cmd", COMMANDS)
def test_cli_approval_for_the_founder_is_recorded_as_such(engine, words, cmd):
    aid = file_card(engine, "directive_execution")
    result = runner.invoke(app, [*cmd, aid, "--as", "cfo", "--owner-words-file", words])
    assert result.exit_code == 0, result.output
    request = engine.approvals.get(aid)
    assert request.status.value == "approved"
    assert request.resolved_by == "cfo"
    identity = request.payload["approval_identity"]
    assert identity == {
        "entrance": "cli",
        "by": "cfo",
        "on_behalf_of": "master",
        "authorization": "verbal",
        "signed": False,
        "owner_words": WORDS,
    }
    shown = engine.get_approval(aid)
    assert shown["resolved_by_label"] == "cfo for the founder (verbal, unsigned)"
    audit = approved_for(engine, aid)[0]
    assert audit["by"] == "cfo" and audit["on_behalf_of"] == "master" and audit["signed"] is False


def test_cli_approval_for_the_founder_books_a_paid_expense(engine, words):
    engine.projects.create(Project(id="p1", name="Shop", type=ProjectType.REVENUE))
    engine.fund_project("p1", 10.0)
    aid = engine.request_paid_expense("p1", 20.0, "tools", "r-example")["approval_id"]
    result = runner.invoke(app, ["approve", aid, "--as", "cfo", "--owner-words-file", words])
    assert result.exit_code == 0, result.output
    assert engine.approvals.get(aid).resolved_by == "cfo"
    assert engine.ledger.get_balance() == pytest.approx(30.0)


@pytest.mark.parametrize("args", [
    ["--as", "cfo"],
    ["--owner-words-file", "WORDS"],
    ["--as", "cfo", "--owner-words-file", "EMPTY"],
    ["--as", "cfo", "--owner-words-file", "MISSING"],
    ["--as", "master", "--owner-words-file", "WORDS"],
    ["--as", "", "--owner-words-file", "WORDS"],
])
def test_cli_approval_needs_both_the_role_and_the_owner_words(engine, words, tmp_path, args):
    empty = tmp_path / "empty.txt"
    empty.write_text("  \n", encoding="utf-8")
    swap = {"WORDS": words, "EMPTY": str(empty), "MISSING": str(tmp_path / "nope.txt")}
    args = [swap.get(a, a) for a in args]
    aid = file_card(engine, "directive_execution")
    result = runner.invoke(app, ["approve", aid, *args])
    assert result.exit_code != 0, result.output
    assert status(engine, aid) == "pending"


def test_cli_can_still_reject(engine):
    aid = file_card(engine, "directive_execution")
    result = runner.invoke(app, ["reject", aid, "--reason", "not now"])
    assert result.exit_code == 0, result.output
    assert engine.approvals.get(aid).resolved_by == "cli"

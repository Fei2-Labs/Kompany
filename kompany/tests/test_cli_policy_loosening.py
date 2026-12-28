"""Command line tool policies: tightening is free, loosening names who does it.

B6 on the command line: loosening a policy without ``--as`` and
``--owner-words-file`` is refused; with both it is recorded as that role for
the founder, unsigned. Tightening needs neither.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from kompany.core.engine import KompanyEngine
from kompany.interfaces.cli import app
from tests.approval_cards import audit_rows

runner = CliRunner()


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


@pytest.fixture
def words(tmp_path):
    path = tmp_path / "owner-words.txt"
    path.write_text("Let the CMO send example mails without asking. (made-up text)", encoding="utf-8")
    return str(path)


def _policy(engine):
    return engine.tool_authorization.get("cmo", "email.send")


def test_cli_loosening_without_the_founder_is_refused(engine):
    result = runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed"])
    assert result.exit_code != 0, result.output
    assert _policy(engine) is None
    assert any(d.get("action") == "policy_loosen" and d.get("entrance") == "cli"
               for d in audit_rows(engine, "approval.refused"))


def test_cli_tightening_needs_nothing(engine, words):
    assert runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed",
                               "--as", "coo", "--owner-words-file", words]).exit_code == 0
    result = runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed", "--requires-approval"])
    assert result.exit_code == 0, result.output
    assert _policy(engine).requires_approval is True
    result = runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--denied"])
    assert result.exit_code == 0, result.output
    assert _policy(engine).allowed is False


def test_cli_loosening_for_the_founder_is_recorded(engine, words):
    result = runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed",
                                 "--as", "coo", "--owner-words-file", words])
    assert result.exit_code == 0, result.output
    assert _policy(engine).allowed is True
    detail = audit_rows(engine, "tool_authorization.policy_updated")[-1]
    assert detail["actor"]["by"] == "coo"
    assert detail["actor"]["on_behalf_of"] == "master"
    assert detail["actor"]["signed"] is False


def test_audit_keeps_role_tool_before_after_and_the_words(engine, words):
    runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed", "--requires-approval",
                        "--as", "coo", "--owner-words-file", words])
    result = runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed",
                                 "--as", "coo", "--owner-words-file", words])
    assert result.exit_code == 0, result.output
    detail = audit_rows(engine, "tool_authorization.policy_updated")[-1]
    assert (detail["agent_role"], detail["tool_name"]) == ("cmo", "email.send")
    assert detail["before"] == {"allowed": True, "requires_approval": True}
    assert detail["after"] == {"allowed": True, "requires_approval": False}
    assert "example mails" in detail["actor"]["owner_words"]


@pytest.mark.parametrize("role,tool", [("*", "email.send"), ("cmo", "email.*"), ("cmo", "email.se?d")])
def test_wildcards_are_refused(engine, words, role, tool):
    result = runner.invoke(app, ["set-tool-policy", role, tool, "--allowed",
                                 "--as", "coo", "--owner-words-file", words])
    assert result.exit_code != 0
    assert engine.tool_authorization.get(role, tool) is None


def test_the_founder_is_told_and_can_undo_in_one_step(engine, words):
    runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed", "--requires-approval",
                        "--as", "coo", "--owner-words-file", words])
    runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed",
                        "--as", "coo", "--owner-words-file", words])
    notices = [r for r in engine.approvals.list_pending()
               if r.action_type == "system_alert" and r.payload.get("tool_name") == "email.send"]
    assert notices and "coo" in notices[-1].summary
    assert audit_rows(engine, "notification.dispatched")

    listed = runner.invoke(app, ["tool-policy-loosened", "--json"])
    assert '"email.send"' in listed.output and '"coo"' in listed.output

    undone = runner.invoke(app, ["tool-policy-undo", "cmo", "email.send"])
    assert undone.exit_code == 0, undone.output
    policy = _policy(engine)
    assert (policy.allowed, policy.requires_approval) == (True, True)
    assert engine.list_loosened_policies() == []


def test_undo_of_a_new_policy_denies_the_tool(engine, words):
    runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed",
                        "--as", "coo", "--owner-words-file", words])
    assert runner.invoke(app, ["tool-policy-undo", "cmo", "email.send"]).exit_code == 0
    assert _policy(engine).allowed is False


def test_list_and_undo_over_http(engine, words, monkeypatch):
    from fastapi.testclient import TestClient

    from kompany.interfaces import api

    runner.invoke(app, ["set-tool-policy", "cmo", "email.send", "--allowed",
                        "--as", "coo", "--owner-words-file", words])
    monkeypatch.setattr(api, "_engine", KompanyEngine())
    c = TestClient(api.app)
    rows = c.get("/tools/policies/loosened").json()
    assert rows[0]["by"] == "coo" and rows[0]["signed"] is False
    r = c.post("/tools/policies/undo-loosening", json={"agent_role": "cmo", "tool_name": "email.send"})
    assert r.status_code == 200, r.text
    assert c.get("/tools/policies/loosened").json() == []

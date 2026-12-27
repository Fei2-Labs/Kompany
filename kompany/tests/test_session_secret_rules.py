"""Who may end all sessions, and what happens when the session secret is missing or damaged.

Only the dashboard login, or the command line here with --as and the
founder's words, may log out everywhere; every other entrance is refused
with approval.refused. If the secret cannot be read, no cookie is valid and
the login says why; a damaged secret is replaced (all sessions end) with an
audit row.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.core.approval_identity import Actor, ApprovalRefused
from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.interfaces.cli import app
from tests.approval_cards import audit_rows

TOKEN = "example-dashboard-token-0123456789abcdef"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.web_dashboard_token = TOKEN
    monkeypatch.setattr(api, "_engine", e)
    return e


def _client():
    return TestClient(api.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 51000))


def _secret(e):
    return e.db.execute("SELECT value FROM company_config WHERE key = 'dashboard_session_secret'").fetchone()


def _login(c):
    r = c.post("/dashboard/login", data={"dashboard_token": TOKEN, "next": "/"}, follow_redirects=False)
    return r


# --- F2: who may end all sessions ------------------------------------------------


def test_the_dashboard_login_may(engine):
    c = _client()
    c.cookies.set("kompany_dashboard_session", _login(c).cookies.get("kompany_dashboard_session"))
    before = _secret(engine)["value"]
    assert c.post("/dashboard/logout-everywhere").status_code == 200
    assert _secret(engine)["value"] != before


def test_a_token_caller_is_refused(engine):
    _login(_client())  # creates the secret
    before = _secret(engine)["value"]
    r = _client().post("/dashboard/logout-everywhere", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 403
    assert _secret(engine)["value"] == before
    assert any(d.get("action") == "sessions_end" and d["entrance"] == "api"
               for d in audit_rows(engine, "approval.refused"))


@pytest.mark.parametrize("actor", [Actor("sdk"), Actor("mcp"), Actor("telegram", chat_id="1001"),
                                   Actor("auto_approve_policy"), Actor("system"), Actor("api"),
                                   Actor("dashboard-local"), Actor("cli")],
                         ids=["sdk", "mcp", "telegram", "auto", "system", "api", "local-without-login", "plain-cli"])
def test_other_entrances_are_refused(engine, actor):
    engine.dashboard_session_secret()
    before = _secret(engine)["value"]
    with pytest.raises(ApprovalRefused):
        engine.end_all_dashboard_sessions(actor=actor)
    assert _secret(engine)["value"] == before
    assert any(d.get("action") == "sessions_end" and d["entrance"] == actor.entrance
               for d in audit_rows(engine, "approval.refused"))


def test_the_command_line_needs_the_role_and_the_words(engine, tmp_path):
    engine.dashboard_session_secret()
    before = _secret(engine)["value"]
    plain = CliRunner().invoke(app, ["dashboard-logout-everywhere"])
    assert plain.exit_code != 0 and "--as" in plain.output
    assert _secret(engine)["value"] == before
    words = tmp_path / "words.txt"
    words.write_text("Log everybody out, please. (made-up)", encoding="utf-8")
    ok = CliRunner().invoke(app, ["dashboard-logout-everywhere", "--as", "coo", "--owner-words-file", str(words)])
    assert ok.exit_code == 0, ok.output
    assert _secret(engine)["value"] != before


# --- F3: fail closed, damaged secret replaced --------------------------------------


def test_an_unreadable_secret_makes_every_cookie_invalid(engine, monkeypatch):
    c = _client()
    cookie = _login(c).cookies.get("kompany_dashboard_session")

    def broken(self):
        raise RuntimeError("example: secret cannot be read")

    monkeypatch.setattr(KompanyEngine, "dashboard_session_secret", broken)
    other = _client()
    other.cookies.set("kompany_dashboard_session", cookie)
    assert other.get("/inbox").status_code == 401
    r = _login(_client())
    assert r.status_code == 503
    assert "session secret" in r.text


def test_no_engine_means_no_valid_cookie(engine, monkeypatch):
    from kompany.interfaces.api_parts.dashboard import _dashboard_session_valid, _dashboard_session_value

    cookie = _dashboard_session_value(TOKEN)
    monkeypatch.setattr(api, "_engine", None)
    assert _dashboard_session_valid(TOKEN, cookie, 3600) is False


@pytest.mark.parametrize("damaged", ["", "short", "z" * 64, "0" * 10])
def test_a_damaged_secret_is_replaced_and_sessions_end(engine, damaged):
    c = _client()
    cookie = _login(c).cookies.get("kompany_dashboard_session")
    engine.db.execute("UPDATE company_config SET value = ? WHERE key = 'dashboard_session_secret'", (damaged,))
    engine.db.commit()
    other = _client()
    other.cookies.set("kompany_dashboard_session", cookie)
    assert other.get("/inbox").status_code == 401
    value = _secret(engine)["value"]
    assert value != damaged and len(value) == 64
    assert audit_rows(engine, "dashboard.session_secret_replaced")

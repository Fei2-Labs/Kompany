"""The login cookie is signed with a secret kept on the server, not with the token alone.

A cookie computed offline from the token is refused; a cookie from the login
form works; ending all sessions (command or button) refuses every older cookie.
"""

from __future__ import annotations

import hashlib
import hmac
import time

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.interfaces.cli import app
from tests.approval_cards import file_card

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


def _login(c):
    r = c.post("/dashboard/login", data={"dashboard_token": TOKEN, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303
    return r.cookies.get("kompany_dashboard_session")


def test_a_cookie_computed_from_the_token_alone_is_refused(engine):
    issued = str(int(time.time()))
    sig = hmac.new(TOKEN.encode(), f"kompany-dashboard-session:{issued}".encode(), hashlib.sha256).hexdigest()
    c = _client()
    c.cookies.set("kompany_dashboard_session", f"{issued}.{sig}")
    aid = file_card(engine, "directive_execution")
    assert c.post(f"/approvals/{aid}/approve", json={}).status_code == 401


def test_a_cookie_from_the_login_form_works(engine):
    c = _client()
    c.cookies.set("kompany_dashboard_session", _login(c))
    aid = file_card(engine, "directive_execution")
    assert c.post(f"/approvals/{aid}/approve", json={}).status_code == 200


def test_the_button_ends_every_session(engine):
    c = _client()
    old = _login(c)
    c.cookies.set("kompany_dashboard_session", old)
    assert c.post("/dashboard/logout-everywhere").status_code == 200
    other = _client()
    other.cookies.set("kompany_dashboard_session", old)
    assert other.get("/inbox").status_code == 401


def test_the_command_ends_every_session(engine, tmp_path):
    c = _client()
    old = _login(c)
    words = tmp_path / "words.txt"
    words.write_text("Log everybody out. (made-up)", encoding="utf-8")
    result = CliRunner().invoke(app, ["dashboard-logout-everywhere", "--as", "coo", "--owner-words-file", str(words)])
    assert result.exit_code == 0, result.output
    other = _client()
    other.cookies.set("kompany_dashboard_session", old)
    assert other.get("/inbox").status_code == 401

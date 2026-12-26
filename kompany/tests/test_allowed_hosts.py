"""KOMPANY_ALLOWED_HOSTS without a dashboard token.

A listed name lets pages answer on that name, but it proves nothing about
who calls: a proxy in front can forward anyone. So without a token the
engine refuses to start with a non-local name unless KOMPANY_ALLOW_OPEN_BIND
is set on purpose, and any non-local name, that switch or a non-local bind
turns local approval without login off. Requests with forwarding headers
never approve.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kompany.core.approval_identity import allowed_host_names, local_approval_off_reason
from kompany.core.engine import KompanyEngine
from kompany.interfaces import api
from kompany.interfaces.api_guard import assert_bind_allowed
from tests.approval_cards import file_card, status

BASE = "http://127.0.0.1:8000"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.web_dashboard_token = ""
    monkeypatch.setattr(api, "_engine", e)
    return e


def _client(base=BASE, addr="127.0.0.1"):
    return TestClient(api.app, base_url=base, client=(addr, 51000))


# --- parsing ---------------------------------------------------------------


def test_names_are_exact_any_case_without_port():
    names, errors = allowed_host_names("Kompany.Example.com:8443, other.example.com")
    assert errors == []
    assert names == {"kompany.example.com", "other.example.com"}


@pytest.mark.parametrize("raw", ["*.example.com", ".example.com", "a.example.com,,b.example.com", "exa?ple.com"])
def test_wildcards_leading_dots_and_empty_entries_are_errors(raw):
    names, errors = allowed_host_names(raw)
    assert errors


# --- starting ----------------------------------------------------------------


def test_a_listed_outside_name_without_token_refuses_to_start(monkeypatch):
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "kompany.example.com")
    with pytest.raises(SystemExit, match="token"):
        assert_bind_allowed("127.0.0.1", None)


def test_a_listed_outside_name_with_the_switch_starts(monkeypatch):
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "kompany.example.com")
    monkeypatch.setenv("KOMPANY_ALLOW_OPEN_BIND", "1")
    assert_bind_allowed("127.0.0.1", None)


def test_a_broken_list_refuses_to_start_even_with_a_token(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "*.example.com")
    with pytest.raises(SystemExit, match="wildcard"):
        assert_bind_allowed("127.0.0.1", SimpleNamespace(web_dashboard_token="t" * 40))


def test_local_names_in_the_list_need_nothing(monkeypatch):
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "localhost,127.0.0.1")
    assert_bind_allowed("127.0.0.1", None)
    assert local_approval_off_reason() is None


# --- what pages answer -------------------------------------------------------


def test_proxy_that_rewrites_host_to_local_still_reads(engine):
    # A proxy that sends Host 127.0.0.1 without forwarding headers cannot be
    # told apart from a local caller; that is why a token is needed behind a proxy.
    assert _client().get("/inbox").status_code == 200


def test_unlisted_outside_name_is_refused(engine):
    assert _client("http://kompany.example.com").get("/inbox").status_code == 421


def test_listed_outside_name_reads_but_cannot_approve(engine, monkeypatch):
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "kompany.example.com")
    monkeypatch.setenv("KOMPANY_ALLOW_OPEN_BIND", "1")
    c = _client("http://kompany.example.com")
    assert c.get("/inbox").status_code == 200
    aid = file_card(engine, "system_alert")
    r = c.post(f"/approvals/{aid}/approve", json={}, headers={"Origin": "http://kompany.example.com"})
    assert r.status_code == 403
    assert status(engine, aid) == "pending"


def test_forwarded_request_reads_but_cannot_approve(engine):
    c = _client()
    assert c.get("/inbox", headers={"X-Forwarded-For": "203.0.113.7"}).status_code == 200
    aid = file_card(engine, "system_alert")
    r = c.post(f"/approvals/{aid}/approve", json={}, headers={"Origin": BASE, "X-Forwarded-For": "203.0.113.7"})
    assert r.status_code == 403
    assert status(engine, aid) == "pending"


@pytest.mark.parametrize("env", [
    {"KOMPANY_ALLOWED_HOSTS": "kompany.example.com", "KOMPANY_ALLOW_OPEN_BIND": "1"},
    {"KOMPANY_ALLOW_OPEN_BIND": "1"},
    {"KOMPANY_BIND_HOST": "0.0.0.0"},
    {"KOMPANY_BIND_HOST": "192.0.2.20"},
])
def test_any_sign_of_outside_reach_turns_local_approval_off(engine, monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    aid = file_card(engine, "system_alert")
    r = _client().post(f"/approvals/{aid}/approve", json={}, headers={"Origin": BASE})
    assert r.status_code == 403
    assert "needs a login" in r.json()["detail"]
    assert status(engine, aid) == "pending"


def test_a_broken_list_counts_as_empty_for_requests(engine, monkeypatch):
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "*.example.com")
    assert _client("http://kompany.example.com").get("/inbox").status_code == 421
    assert _client().get("/inbox").status_code == 200

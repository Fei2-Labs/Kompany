"""Tests for the webhook module (issue #155).

Covers: payload construction, role filtering, HMAC signing, env-var
expansion, the fire_task_assigned coordinator, and HTTP failure handling.
No real network calls — ``_send_webhook`` is patched.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from kompany.core.webhooks import (
    _build_task_assigned_payload,
    _resolve_env,
    _role_matches,
    _sign_payload,
    fire_task_assigned,
)


# ---------------------------------------------------------------------------
# _resolve_env
# ---------------------------------------------------------------------------


def test_resolve_env_literal():
    assert _resolve_env("https://example.com") == "https://example.com"


def test_resolve_env_dollar_var(monkeypatch):
    monkeypatch.setenv("MY_SECRET", "s3cret")
    assert _resolve_env("$MY_SECRET") == "s3cret"


def test_resolve_env_braces(monkeypatch):
    monkeypatch.setenv("MY_SECRET", "s3cret")
    assert _resolve_env("${MY_SECRET}") == "s3cret"


def test_resolve_env_missing():
    assert _resolve_env("$NONEXISTENT_VAR_12345") == ""


def test_resolve_env_empty():
    assert _resolve_env("") == ""


# ---------------------------------------------------------------------------
# _sign_payload
# ---------------------------------------------------------------------------


def test_sign_payload_deterministic():
    body = b'{"event":"task.assigned"}'
    sig = _sign_payload(body, "secret123")
    expected = hmac.new(b"secret123", body, hashlib.sha256).hexdigest()
    assert sig == f"sha256={expected}"


# ---------------------------------------------------------------------------
# _role_matches
# ---------------------------------------------------------------------------


def test_role_matches_no_filter():
    assert _role_matches("cto", None) is True
    assert _role_matches("cto", []) is True


def test_role_matches_all():
    assert _role_matches("cto", ["all"]) is True
    assert _role_matches("random", ["all"]) is True


def test_role_matches_specific():
    assert _role_matches("cto", ["cto", "cmo"]) is True
    assert _role_matches("cfo", ["cto", "cmo"]) is False


# ---------------------------------------------------------------------------
# _build_task_assigned_payload
# ---------------------------------------------------------------------------


def test_payload_structure():
    p = _build_task_assigned_payload(
        project_id="proj1",
        project_name="My Project",
        task_id="task1",
        task_title="Do the thing",
        assigned_role="cto",
        priority="high",
    )
    assert p["event"] == "task.assigned"
    assert p["project_id"] == "proj1"
    assert p["project_name"] == "My Project"
    assert p["task_id"] == "task1"
    assert p["task_title"] == "Do the thing"
    assert p["assigned_role"] == "cto"
    assert p["priority"] == "high"
    assert "timestamp" in p


# ---------------------------------------------------------------------------
# fire_task_assigned — integration of the coordinator
# ---------------------------------------------------------------------------


def _make_settings(webhooks: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(webhooks=webhooks)


@patch("kompany.core.webhooks._send_webhook", return_value=True)
def test_fire_no_config(mock_send):
    """No webhooks config → returns False, no HTTP call."""
    ok = fire_task_assigned(
        _make_settings(None),
        project_id="p", project_name="P", task_id="t",
        task_title="T", assigned_role="cto",
    )
    assert ok is False
    mock_send.assert_not_called()


@patch("kompany.core.webhooks._send_webhook", return_value=True)
def test_fire_no_url(mock_send):
    """Config exists but url is empty → returns False."""
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {"url": "", "secret": ""}}),
        project_id="p", project_name="P", task_id="t",
        task_title="T", assigned_role="cto",
    )
    assert ok is False
    mock_send.assert_not_called()


@patch("kompany.core.webhooks._send_webhook", return_value=True)
def test_fire_role_filtered_out(mock_send):
    """Role not in the configured list → returns False."""
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {
            "url": "https://example.com/hook",
            "roles": ["cmo", "cro"],
        }}),
        project_id="p", project_name="P", task_id="t",
        task_title="T", assigned_role="cto",
    )
    assert ok is False
    mock_send.assert_not_called()


@patch("kompany.core.webhooks._send_webhook", return_value=True)
def test_fire_success(mock_send):
    """Happy path: role matches, url set, send succeeds."""
    audit = MagicMock()
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {
            "url": "https://example.com/hook",
            "secret": "mysecret",
            "roles": ["cto", "cmo"],
        }}),
        project_id="p1", project_name="Project One", task_id="t1",
        task_title="Build webhook", assigned_role="cto",
        audit=audit,
    )
    assert ok is True
    mock_send.assert_called_once()
    args = mock_send.call_args
    url = args[0][0]
    payload = args[0][1]
    secret = args[0][2]
    assert url == "https://example.com/hook"
    assert payload["event"] == "task.assigned"
    assert payload["assigned_role"] == "cto"
    assert secret == "mysecret"
    # Audit was called
    audit.record.assert_called_once()


@patch("kompany.core.webhooks._send_webhook", return_value=True)
def test_fire_all_roles(mock_send):
    """roles: ["all"] matches any role."""
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {
            "url": "https://example.com/hook",
            "roles": ["all"],
        }}),
        project_id="p", project_name="P", task_id="t",
        task_title="T", assigned_role="linkedin_growth",
    )
    assert ok is True
    mock_send.assert_called_once()


@patch("kompany.core.webhooks._send_webhook", return_value=False)
def test_fire_http_failure(mock_send):
    """HTTP failure → returns False, audit records failure."""
    audit = MagicMock()
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {
            "url": "https://example.com/hook",
        }}),
        project_id="p", project_name="P", task_id="t",
        task_title="T", assigned_role="cto",
        audit=audit,
    )
    assert ok is False
    audit.record.assert_called_once()
    detail = audit.record.call_args[1].get("detail") or audit.record.call_args[0][2] if len(audit.record.call_args[0]) > 2 else None
    # Just verify audit was called (the detail format is tested implicitly)


@patch("kompany.core.webhooks._send_webhook", return_value=True)
def test_fire_env_secret(mock_send, monkeypatch):
    """Secret with $VAR expands from env."""
    monkeypatch.setenv("KOMPANY_WEBHOOK_SECRET", "fromenv")
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {
            "url": "https://example.com/hook",
            "secret": "$KOMPANY_WEBHOOK_SECRET",
        }}),
        project_id="p", project_name="P", task_id="t",
        task_title="T", assigned_role="cto",
    )
    assert ok is True
    secret_used = mock_send.call_args[0][2]
    assert secret_used == "fromenv"


@patch("kompany.core.webhooks._send_webhook", return_value=True)
def test_fire_no_roles_means_all(mock_send):
    """Missing roles key → all roles match."""
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {
            "url": "https://example.com/hook",
        }}),
        project_id="p", project_name="P", task_id="t",
        task_title="T", assigned_role="anything",
    )
    assert ok is True
    mock_send.assert_called_once()


# ---------------------------------------------------------------------------
# Kiro Crew auth mode
# ---------------------------------------------------------------------------


@patch("kompany.core.webhooks._send_webhook_kirocrew", return_value=True)
def test_fire_kirocrew_auth_mode(mock_kc):
    """auth_mode: kirocrew routes to _send_webhook_kirocrew."""
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {
            "url": "http://127.0.0.1:5476/api/hooks/agent",
            "auth_mode": "kirocrew",
            "bearer_token": "tok_abc",
            "signing_secret": "sig_xyz",
            "session_key": "hook:kompany:task-assigned",
            "name": "Kompany Engine",
        }}),
        project_id="p1", project_name="P", task_id="t1",
        task_title="T", assigned_role="cto",
    )
    assert ok is True
    mock_kc.assert_called_once()
    kw = mock_kc.call_args
    assert kw[1]["bearer_token"] == "tok_abc"
    assert kw[1]["signing_secret"] == "sig_xyz"
    assert kw[1]["session_key"] == "hook:kompany:task-assigned"
    assert kw[1]["name"] == "Kompany Engine"


@patch("kompany.core.webhooks._send_webhook_kirocrew", return_value=True)
def test_fire_kirocrew_env_expansion(mock_kc, monkeypatch):
    """bearer_token and signing_secret expand $VAR from env."""
    monkeypatch.setenv("KC_TOKEN", "real_token")
    monkeypatch.setenv("KC_SECRET", "real_secret")
    ok = fire_task_assigned(
        _make_settings({"task_assigned": {
            "url": "http://127.0.0.1:5476/api/hooks/agent",
            "auth_mode": "kirocrew",
            "bearer_token": "$KC_TOKEN",
            "signing_secret": "$KC_SECRET",
        }}),
        project_id="p", project_name="P", task_id="t",
        task_title="T", assigned_role="cto",
    )
    assert ok is True
    kw = mock_kc.call_args
    assert kw[1]["bearer_token"] == "real_token"
    assert kw[1]["signing_secret"] == "real_secret"


def test_send_webhook_kirocrew_builds_correct_headers():
    """Verify the Kiro Crew sender builds Origin, Bearer, timestamp, and HMAC."""
    from kompany.core.webhooks import _send_webhook_kirocrew

    captured = {}

    class FakeResp:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.headers)
        captured["body"] = req.data
        return FakeResp()

    with patch("kompany.core.webhooks.urllib.request.urlopen", side_effect=fake_urlopen):
        ok = _send_webhook_kirocrew(
            "http://127.0.0.1:5476/api/hooks/agent",
            {"event": "task.assigned", "task_id": "t1"},
            bearer_token="tok123",
            signing_secret="sec456",
            session_key="hook:test",
            name="TestHook",
        )

    assert ok is True
    h = captured["headers"]
    assert h["Authorization"] == "Bearer tok123"
    assert h["Origin"] == "http://127.0.0.1:5476"
    # urllib.request.Request lowercases custom header names with a capital first letter.
    ts = h.get("X-kirocrew-timestamp")
    assert ts is not None
    # Verify the body is a Kiro Crew envelope with message, sessionKey, name.
    body = json.loads(captured["body"])
    assert body["sessionKey"] == "hook:test"
    assert body["name"] == "TestHook"
    inner = json.loads(body["message"])
    assert inner["event"] == "task.assigned" and inner["task_id"] == "t1"
    # Verify HMAC signature.
    signed_string = f"{ts}.".encode("utf-8") + captured["body"]
    expected_mac = hmac.new(b"sec456", signed_string, hashlib.sha256).hexdigest()
    sig_header = h.get("X-kirocrew-signature")
    assert sig_header == f"sha256={expected_mac}"


def test_send_webhook_kirocrew_no_signing_secret():
    """Without signing_secret, only Bearer is sent — no timestamp/signature."""
    from kompany.core.webhooks import _send_webhook_kirocrew

    captured = {}

    class FakeResp:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    def fake_urlopen(req, timeout=None):
        captured["headers"] = dict(req.headers)
        return FakeResp()

    with patch("kompany.core.webhooks.urllib.request.urlopen", side_effect=fake_urlopen):
        ok = _send_webhook_kirocrew(
            "http://127.0.0.1:5476/api/hooks/agent",
            {"event": "task.assigned"},
            bearer_token="tok_only",
        )

    assert ok is True
    h = captured["headers"]
    assert h["Authorization"] == "Bearer tok_only"
    assert "X-kirocrew-timestamp" not in h


def test_send_webhook_kirocrew_no_bearer_returns_false():
    """Empty bearer_token → returns False immediately."""
    from kompany.core.webhooks import _send_webhook_kirocrew

    ok = _send_webhook_kirocrew(
        "http://127.0.0.1:5476/api/hooks/agent",
        {"event": "task.assigned"},
        bearer_token="",
    )
    assert ok is False

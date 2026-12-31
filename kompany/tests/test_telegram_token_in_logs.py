"""I4R2-4: the bot token never reaches a log, an answer or doctor.

A failed Telegram call is logged with the action and the kind of error only,
never the text or traceback of the exception (they can hold the request
address, and with it the token). Two invented tokens: a malformed one (with a
space, as a bad paste gives) and a normal-looking one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from kompany.channels.telegram import TelegramWorker
from tests.test_workspace_login_and_bot import (  # noqa: F401 — fixtures used by name
    LOCAL,
    _connect,
    _local_client,
    engine,
    registry,
)

MALFORMED = "123456:bad token-example"
NORMAL = "987654321:AAEinventedExampleTokenForTests0123456789"
TOKENS = {"malformed": MALFORMED, "normal-looking": NORMAL}


def _no_token_anywhere(caplog, token: str, *extra: str) -> None:
    secret = token.split(":", 1)[1]
    text = caplog.text + "".join(extra)
    for record in caplog.records:
        text += record.getMessage()
        if record.exc_info:
            text += logging.Formatter().formatException(record.exc_info)
    assert secret not in text and token not in text
    assert "api.telegram.org/bot" not in text


def _failing_network(monkeypatch):
    """urlopen fails the way a network error can: its text holds the address."""

    def urlopen(req, timeout=30):
        raise urllib.error.URLError(f"connection refused while opening {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def _prepare(kind: str, monkeypatch) -> str:
    token = TOKENS[kind]
    if kind == "normal-looking":
        _failing_network(monkeypatch)
    # The malformed token fails in the real urllib before any connection (offline as well).
    return token


@pytest.mark.parametrize("kind", list(TOKENS))
def test_a_failed_poll_logs_no_token(kind, monkeypatch, caplog):
    token = _prepare(kind, monkeypatch)
    caplog.set_level(logging.DEBUG)
    worker = TelegramWorker(SimpleNamespace(settings=SimpleNamespace(telegram_bot_token=token)))

    async def stop_after_one_round(_seconds):
        worker._stopped.set()

    worker._sleeper = stop_after_one_round
    asyncio.run(worker._loop())
    assert any("telegram poll failed" in r.getMessage() for r in caplog.records)
    _no_token_anywhere(caplog, token)


@pytest.mark.parametrize("kind", list(TOKENS))
def test_a_failed_send_logs_no_token(kind, monkeypatch, caplog):
    token = _prepare(kind, monkeypatch)
    caplog.set_level(logging.DEBUG)
    worker = TelegramWorker(SimpleNamespace(settings=SimpleNamespace(telegram_bot_token=token)))
    assert worker._send("111", "hello") is None
    assert any("telegram sendMessage failed" in r.getMessage() for r in caplog.records)
    _no_token_anywhere(caplog, token)


@pytest.mark.parametrize("kind", list(TOKENS))
def test_the_transport_error_itself_carries_no_token(kind, monkeypatch):
    from kompany.channels.telegram import TelegramCallFailed, build_urllib_transport

    token = _prepare(kind, monkeypatch)
    with pytest.raises(TelegramCallFailed) as err:
        build_urllib_transport(token)("getMe", {})
    secret = token.split(":", 1)[1]
    assert secret not in str(err.value) and secret not in repr(err.value)
    assert err.value.__cause__ is None and err.value.__context__ is None


@pytest.mark.parametrize("kind", list(TOKENS))
def test_connect_answers_and_logs_without_the_token(engine, kind, monkeypatch, caplog):
    from kompany.core.approval_identity import CLI, Actor

    token = _prepare(kind, monkeypatch)
    caplog.set_level(logging.DEBUG)
    engine.set_credential("telegram_bot_token", token, actor=Actor(CLI))
    engine.set_credential("telegram_allowed_chat_ids", "111", actor=Actor(CLI))
    r = _connect(_local_client(), {"bot_token": "", "allowed_chat_ids": "111"}, LOCAL)
    assert r.status_code == 200 and r.json()["ok"] is False
    _no_token_anywhere(caplog, token, r.text)


@pytest.mark.parametrize("kind", list(TOKENS))
def test_doctor_shows_no_token(engine, kind, monkeypatch, caplog):
    from kompany.core.approval_identity import CLI, Actor
    from kompany.core.doctor import run_doctor

    token = _prepare(kind, monkeypatch)
    caplog.set_level(logging.DEBUG)
    engine.set_credential("telegram_bot_token", token, actor=Actor(CLI))
    engine.settings.telegram_bot_token = token
    report = run_doctor(engine, persist=False)
    status = engine.channels_status()
    _no_token_anywhere(caplog, token, json.dumps(report, default=str), json.dumps(status, default=str))


def test_connect_says_restart_first_when_a_restart_is_needed(engine, monkeypatch):
    from kompany.core import restart_needed
    from kompany.core.approval_identity import CLI, Actor

    _failing_network(monkeypatch)
    engine.set_credential("telegram_bot_token", NORMAL, actor=Actor(CLI))
    engine.set_credential("telegram_allowed_chat_ids", "111", actor=Actor(CLI))
    monkeypatch.setattr(restart_needed, "pending_here", lambda: {"pid": 1})
    r = _connect(_local_client(), {"bot_token": "", "allowed_chat_ids": "111"}, LOCAL)
    assert r.status_code == 200 and r.json()["ok"] is False
    assert restart_needed.RESTART_TEXT in r.json()["detail"], r.text
    assert "check the bot token" not in r.json()["detail"]

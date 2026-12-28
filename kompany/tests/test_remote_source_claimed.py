"""The audit row of a remote command says whether its source was checked.

A Telegram source sent through the HTTP remote-command route is only what the
caller claims (chat ids are not secrets); a mobile source is checked with the
mobile token.
"""

from __future__ import annotations

import pytest

from kompany.core.approval_identity import Actor
from kompany.core.engine import KompanyEngine
from tests.approval_cards import audit_rows, file_card


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    e.settings.telegram_allowed_chat_ids = "1001"
    e.settings.mobile_remote_token = "example-mobile-token-0000000000000"
    return e


def test_a_telegram_source_is_recorded_as_claimed(engine):
    aid = file_card(engine, "directive_execution")
    engine.handle_remote_command({"source": "telegram", "chat_id": "1001", "text": f"reject {aid} no"},
                                 actor=Actor("api"))
    row = [d for d in audit_rows(engine, "remote_command.executed") if d.get("source") == "telegram"][-1]
    assert row["source_verified"] is False


def test_a_mobile_source_is_recorded_as_checked(engine):
    engine.handle_remote_command({"source": "mobile", "bearer_token": "example-mobile-token-0000000000000",
                                  "text": "status"}, actor=Actor("api"))
    row = [d for d in audit_rows(engine, "remote_command.executed") if d.get("source") == "mobile"][-1]
    assert row["source_verified"] is True

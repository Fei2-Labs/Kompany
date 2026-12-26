"""A dashboard token kept in the vault counts like any other.

It is remembered at start and when it is set, and a vault token satisfies the
start check for outside host names.
"""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from kompany.core.engine import KompanyEngine

TOKEN = "example-dashboard-token-0123456789abcdef"


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    e = KompanyEngine()
    e.initialize_company("Example Co", 50.0)
    return e


def test_a_vault_token_is_remembered_at_start(vault):
    vault.credentials.set("web_dashboard_token", TOKEN)
    again = KompanyEngine()
    assert again.settings.web_dashboard_token == TOKEN
    assert again.dashboard_token_was_set()


def test_setting_the_token_remembers_it(vault):
    from kompany.core.approval_identity import Actor

    vault.set_credential("web_dashboard_token", TOKEN, actor=Actor("cli"))
    assert vault.dashboard_token_was_set()


def test_a_vault_token_satisfies_the_start_check(vault, monkeypatch):
    from kompany.interfaces.server_boot import effective_settings
    from kompany.interfaces.api_guard import assert_bind_allowed

    vault.credentials.set("web_dashboard_token", TOKEN)
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "kompany.example.com")
    assert_bind_allowed("127.0.0.1", effective_settings())


def test_without_any_token_the_start_check_still_refuses(vault, monkeypatch):
    from kompany.interfaces.server_boot import effective_settings
    from kompany.interfaces.api_guard import assert_bind_allowed

    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "kompany.example.com")
    with pytest.raises(SystemExit):
        assert_bind_allowed("127.0.0.1", effective_settings())

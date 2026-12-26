"""A dashboard token in config.yaml is read, as the instructions say.

Order, the same as for the other credentials in config.yaml (custom_llm):
the file over the environment, the vault only when both are empty. A file
that other users can read gets a warning.
"""

from __future__ import annotations

import logging
import os

import pytest

from kompany.config.settings import KompanySettings

TOKEN = "example-yaml-dashboard-token-0123456789abcdef"


def _write(tmp_path, monkeypatch, mode=0o600, token=TOKEN):
    data = tmp_path / "kompany-data"
    data.mkdir(exist_ok=True)
    cfg = data / "config.yaml"
    cfg.write_text(f"web_dashboard_token: {token}\n", encoding="utf-8")
    os.chmod(cfg, mode)
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(data))
    return cfg


def test_the_token_in_config_yaml_is_read(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch)
    assert KompanySettings.load(None).web_dashboard_token == TOKEN


def test_the_file_wins_over_the_environment_like_other_credentials(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch)
    monkeypatch.setenv("WEB_DASHBOARD_TOKEN", "example-env-token-0123456789abcdefghij")
    assert KompanySettings.load(None).web_dashboard_token == TOKEN


def test_a_file_readable_by_others_is_warned_about(tmp_path, monkeypatch, caplog):
    _write(tmp_path, monkeypatch, mode=0o644)
    with caplog.at_level(logging.WARNING):
        KompanySettings.load(None)
    assert any("readable by other users" in m for m in caplog.messages)


def test_a_private_file_is_not_warned_about(tmp_path, monkeypatch, caplog):
    _write(tmp_path, monkeypatch, mode=0o600)
    with caplog.at_level(logging.WARNING):
        KompanySettings.load(None)
    assert not any("readable by other users" in m for m in caplog.messages)


def test_the_file_token_satisfies_the_start_check(tmp_path, monkeypatch):
    from kompany.interfaces.api_guard import assert_bind_allowed
    from kompany.interfaces.server_boot import effective_settings

    _write(tmp_path, monkeypatch)
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "kompany.example.com")
    assert_bind_allowed("192.0.2.10", effective_settings())


def test_the_engine_remembers_a_file_token(tmp_path, monkeypatch):
    from kompany.core.engine import KompanyEngine

    _write(tmp_path, monkeypatch)
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    engine = KompanyEngine()
    assert engine.settings.web_dashboard_token == TOKEN
    assert engine.dashboard_token_was_set()

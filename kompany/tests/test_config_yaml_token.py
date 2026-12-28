"""Where the dashboard token comes from: environment, then vault, then config.yaml.

Every reader (engine, start check, stdio proxy, remote service) uses this one
order. A different token in config.yaml is ignored, and the start says so
without printing any part of a value. A file readable by others is warned about.
"""

from __future__ import annotations

import logging
import os

import pytest
from cryptography.fernet import Fernet

ENV = "example-env-dashboard-token-0123456789abcdef"
VAULT = "example-vault-dashboard-token-0123456789abcd"
FILE = "example-file-dashboard-token-0123456789abcde"


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "kompany-data"
    d.mkdir()
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(d))
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    return d


def _sources(data, monkeypatch, env=None, vault=None, file=None, mode=0o600):
    from kompany.core.engine import KompanyEngine

    if vault:
        KompanyEngine().credentials.set("web_dashboard_token", vault)
    if file:
        cfg = data / "config.yaml"
        cfg.write_text(f"web_dashboard_token: {file}\n", encoding="utf-8")
        os.chmod(cfg, mode)
    if env:
        monkeypatch.setenv("WEB_DASHBOARD_TOKEN", env)


def _readers():
    from kompany.core.effective_settings import load_effective_settings
    from kompany.core.engine import KompanyEngine
    from kompany.interfaces import mcp_proxy

    return {
        "engine": KompanyEngine().settings.web_dashboard_token,
        "start check": load_effective_settings(None).web_dashboard_token,
        "proxy and remote service": mcp_proxy._proxy_token(),
    }


CASES = [
    ({"env": ENV}, ENV, False),
    ({"vault": VAULT}, VAULT, False),
    ({"file": FILE}, FILE, False),
    ({"env": ENV, "vault": VAULT}, ENV, False),
    ({"env": ENV, "file": FILE}, ENV, True),
    ({"vault": VAULT, "file": FILE}, VAULT, True),
    ({"env": ENV, "vault": VAULT, "file": FILE}, ENV, True),
    ({"env": ENV, "file": ENV}, ENV, False),
    ({"vault": VAULT, "file": VAULT}, VAULT, False),
]


@pytest.mark.parametrize("sources,expected,ignored", CASES,
                         ids=["env", "vault", "file", "env+vault", "env+file", "vault+file", "all three",
                              "env=file", "vault=file"])
def test_every_reader_uses_the_same_order(data, monkeypatch, caplog, sources, expected, ignored):
    _sources(data, monkeypatch, **sources)
    with caplog.at_level(logging.WARNING):
        readers = _readers()
    assert set(readers.values()) == {expected}, readers
    said = [m for m in caplog.messages if "config.yaml is ignored" in m]
    assert bool(said) == ignored, caplog.messages
    for message in caplog.messages:
        for value in (ENV, VAULT, FILE):
            assert value not in message and value[:12] not in message


def test_upgrade_with_a_forgotten_old_entry_keeps_the_token_in_use(data, monkeypatch):
    from fastapi.testclient import TestClient

    from kompany.core.engine import KompanyEngine
    from kompany.interfaces import api

    _sources(data, monkeypatch, env=ENV, file=FILE)
    monkeypatch.setattr(api, "_engine", KompanyEngine())
    c = TestClient(api.app, base_url="http://127.0.0.1:8000")
    ok = c.post("/dashboard/login", data={"dashboard_token": ENV, "next": "/"}, follow_redirects=False)
    assert ok.status_code == 303
    old = c.post("/dashboard/login", data={"dashboard_token": FILE, "next": "/"}, follow_redirects=False)
    assert old.status_code == 401


def test_a_file_readable_by_others_is_warned_about(data, monkeypatch, caplog):
    from kompany.config.settings import KompanySettings

    _sources(data, monkeypatch, file=FILE, mode=0o644)
    with caplog.at_level(logging.WARNING):
        KompanySettings.load(None)
    assert any("readable by other users" in m for m in caplog.messages)


def test_a_private_file_is_not_warned_about(data, monkeypatch, caplog):
    from kompany.config.settings import KompanySettings

    _sources(data, monkeypatch, file=FILE, mode=0o600)
    with caplog.at_level(logging.WARNING):
        KompanySettings.load(None)
    assert not any("readable by other users" in m for m in caplog.messages)


def test_the_file_token_satisfies_the_start_check(data, monkeypatch):
    from kompany.interfaces.api_guard import assert_bind_allowed
    from kompany.interfaces.server_boot import effective_settings

    _sources(data, monkeypatch, file=FILE)
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "kompany.example.com")
    assert_bind_allowed("192.0.2.10", effective_settings())

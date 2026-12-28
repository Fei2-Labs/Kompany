"""The stdio proxy and the remote read service find a token kept only in the vault.

They use the same path as the engine: environment, config.yaml, then vault.
"""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from kompany.core.engine import KompanyEngine

TOKEN = "example-vault-dashboard-token-0123456789abcdef"


@pytest.fixture
def vault_only(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    e = KompanyEngine()
    e.credentials.set("web_dashboard_token", TOKEN)
    return e


def test_the_proxy_token_comes_from_the_vault(vault_only):
    from kompany.interfaces import mcp_proxy

    assert mcp_proxy._proxy_token() == TOKEN


def test_the_remote_service_sends_the_vault_token_to_the_engine(vault_only, monkeypatch):
    import urllib.request

    from kompany.interfaces import mcp_http, mcp_proxy

    seen: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"version": "0.0.0-example"}'

    def fake_urlopen(req, timeout=0):
        seen.append(req.headers.get("Authorization", ""))
        return _Resp()

    monkeypatch.setattr(mcp_proxy, "discover_sidecar", lambda *a, **k: {"port": 1})
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert mcp_http._engine_version() == "0.0.0-example"
    assert seen == [f"Bearer {TOKEN}"]

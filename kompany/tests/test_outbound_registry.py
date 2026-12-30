"""Every way out of the machine is listed here, and each one passes the restart check.

After a restore, until the restart, nothing may leave the machine
(``core/restart_needed.py``). This test finds every file that can open a
network connection or start a sending program, and fails when one appears
that is not listed below. A listed file is either guarded (it calls
``refuse_outbound``, or ``check_url`` which calls it) or stays open for the
reason written next to it.
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "kompany"

WAY_OUT = re.compile(
    r'urlopen|httpx\.(get|post|put|request|stream|Client|AsyncClient)|smtplib\.SMTP|boto3\.client'
    r'|socket\.create_connection|\["gh"|"push"|_invoke_provider|getaddrinfo'
)

GUARDED = "guarded"

REGISTRY = {
    "channels/telegram.py": GUARDED,
    "core/agent_tools/net_guard.py": GUARDED,  # check_url: web and browser tools, extensions, update feed
    "core/agent_tools/web_tools.py": GUARDED,
    "core/credential_broker.py": GUARDED,
    "core/extensions/worker.py": "uses net_guard.fetch_with_guard / check_url (guarded there)",
    "core/self_update/promotion.py": GUARDED,
    "core/self_update/workspace.py": GUARDED,
    "core/updater/feed.py": GUARDED,
    "core/webhooks.py": GUARDED,
    "integrations/email_smtp.py": GUARDED,
    "interfaces/api_parts/integrations.py": GUARDED,
    "interfaces/api_parts/ops.py": GUARDED,
    "llm/client_parts/_provider_mixin.py": GUARDED,  # every model provider call
    "llm/client_parts/_watchdog_mixin.py": "calls _invoke_provider (guarded in _provider_mixin)",
    "llm/client.py": "calls _invoke_provider (guarded in _provider_mixin)",
    "llm/oauth/openai_pkce.py": GUARDED,
    "notifications.py": GUARDED,
    "state/remote_backup.py": GUARDED,
    # Open on purpose, loopback only (this machine), never outside:
    "core/daemon_ops.py": "local only: status probe of the engine on 127.0.0.1",
    "interfaces/api_parts/system.py": "local only: probe of a browser debugging port on 127.0.0.1",
    "interfaces/mcp_http.py": "local only: version probe of the engine on this machine",
    "interfaces/mcp_proxy.py": "another program (the MCP proxy): it never restored a backup, its own process has no mark",
}


def _ways_out() -> set[str]:
    found = set()
    for path in SRC.rglob("*.py"):
        if WAY_OUT.search(path.read_text()):
            found.add(str(path.relative_to(SRC)))
    return found


def test_every_way_out_is_listed():
    unlisted = sorted(_ways_out() - set(REGISTRY))
    assert unlisted == [], f"new way out of the machine, list it and guard it: {unlisted}"


def test_every_guarded_way_out_has_the_check():
    missing = [name for name, why in REGISTRY.items() if why == GUARDED
               and "refuse_outbound" not in (SRC / name).read_text() and "pending_text" not in (SRC / name).read_text()]
    assert missing == []


def test_the_registry_has_no_stale_entries():
    assert sorted(set(REGISTRY) - _ways_out()) == []


def test_after_a_restore_a_remote_backup_upload_is_refused(monkeypatch):
    from kompany.core import restart_needed
    from kompany.core.restart_needed import RestartRequired
    from kompany.state import remote_backup

    calls = []

    class Client:
        def put_object(self, **kw):
            calls.append(kw)

    monkeypatch.setattr(restart_needed, "_pending", {"pid": 1, "backup_id": "x"})
    cfg = remote_backup.RemoteBackupConfig.from_dict({
        "bucket": "b", "passphrase": "example-passphrase-1234", "endpoint_url": "https://s3.example.com",
        "access_key_id": "example-id", "secret_access_key": "example-secret"})
    import pytest

    with pytest.raises(RestartRequired):
        remote_backup.upload_bundle(cfg, Path("/nonexistent"), client=Client())
    assert calls == []


def test_after_a_restore_a_model_provider_call_is_refused(monkeypatch):
    import pytest

    from kompany.core import restart_needed
    from kompany.core.restart_needed import RestartRequired
    from kompany.llm.client import LLMClient

    monkeypatch.setattr(restart_needed, "_pending", {"pid": 1, "backup_id": "x"})
    client = LLMClient.__new__(LLMClient)
    with pytest.raises(RestartRequired):
        client._invoke_provider("anthropic", "model", "system", "prompt", 10, agent_name="x", directive_id=None)

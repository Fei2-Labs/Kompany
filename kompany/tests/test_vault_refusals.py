"""Rotating the vault key from the API, the SDK, MCP or a web page is refused with the command (R13 point 14, N1).

Every entrance: 403 (or an MCP error) naming ``kompany vault rotate-key``,
an audit row without the key, the vault and the key files untouched, and
the key that was sent is never repeated. No entrance is told to approve it
somewhere, since nothing can allow it.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from kompany.core.approval_identity import Actor, VaultKeyRotationRefused
from kompany.core.engine import KompanyEngine
from kompany.core.vault_refusals import ROTATION_COMMAND_TEXT, WEB_ROTATION_NOTE
from kompany.state import vault_keyring as kr

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    e = KompanyEngine()
    e.initialize_company("Example Co", 1.0)
    e.credentials.set("openai_api_key", "example-secret-value")
    return e


def _files(engine) -> dict:
    d = Path(engine.settings.data_dir)
    out = {}
    for name in (kr.KEY_FILENAME, kr.KEYRING_FILENAME):
        p = d / name
        out[name] = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None
    out["vault"] = engine.db.execute("SELECT name, ciphertext FROM credential_vault ORDER BY name").fetchall()
    return out


def _refusals(engine) -> list[dict]:
    rows = engine.db.execute(
        "SELECT detail FROM audit_log WHERE event_type = 'approval.refused' ORDER BY rowid").fetchall()
    return [json.loads(r[0]) for r in rows if json.loads(r[0]).get("action") == "vault_key.rotate"]


def _no_key_anywhere(engine, key: str) -> None:
    rows = engine.db.execute("SELECT detail, action FROM audit_log").fetchall()
    assert key not in json.dumps([list(r) for r in rows])


@pytest.mark.parametrize("entrance", ["dashboard", "dashboard-local", "api", "sdk", "mcp", "telegram", "cli", "master"])
def test_the_engine_refuses_every_entrance_with_the_command(engine, entrance):
    key = Fernet.generate_key().decode()
    before = _files(engine)
    with pytest.raises(VaultKeyRotationRefused) as refused:
        engine.rotate_credential_key(key, actor=Actor(entrance))
    assert "kompany vault rotate-key" in str(refused.value) and "--compromised" in str(refused.value)
    assert "approve" not in str(refused.value).lower() and key not in str(refused.value)
    assert _files(engine) == before
    assert [r["entrance"] for r in _refusals(engine)] == [entrance]
    _no_key_anywhere(engine, key)
    assert engine.credentials.get("openai_api_key") == "example-secret-value"


def test_rotation_through_api_sdk_and_mcp_is_403_with_the_command(engine, monkeypatch):
    from kompany.interfaces import api
    from kompany.interfaces.mcp_dispatch import dispatch_tool
    from kompany.interfaces.sdk import Kompany

    key = Fernet.generate_key().decode()
    before = _files(engine)

    # API: 403 with the command, also for a body without the field or with a wrong type.
    monkeypatch.setattr(api, "_engine", engine)
    client = TestClient(api.app)
    for body in ({"new_vault_key": key}, {}, {"new_vault_key": [key]}, {"other": key}):
        r = client.post("/credentials/rotate-key", json=body)
        assert r.status_code == 403, (body, r.status_code, r.text)
        assert "kompany vault rotate-key" in r.json()["detail"] and key not in r.text

    # SDK: refused with the command; the key is not passed on.
    seen = []
    real = engine.rotate_credential_key
    monkeypatch.setattr(engine, "rotate_credential_key",
                        lambda new_vault_key="", *, actor: seen.append(new_vault_key) or real(new_vault_key, actor=actor))
    monkeypatch.setattr("kompany.interfaces.sdk.KompanyEngine", lambda config_path=None: engine)
    with pytest.raises(VaultKeyRotationRefused, match="kompany vault rotate-key"):
        Kompany().rotate_credential_key(key)
    assert seen == [""]

    # MCP: an error naming the command, without "approve it in the dashboard"; no key needed.
    for args in ({"new_vault_key": key}, {}):
        answer = dispatch_tool(engine, "kompany_rotate_credential_key", args)
        assert answer["error"].startswith("refused: ") and "kompany vault rotate-key" in answer["error"]
        assert answer["status"] == 403 and "dashboard" not in answer["error"].lower()
        assert key not in json.dumps(answer)

    assert _files(engine) == before
    entrances = [r["entrance"] for r in _refusals(engine)]
    assert entrances.count("sdk") == 1 and entrances.count("mcp") == 2 and len(entrances) == 7
    _no_key_anywhere(engine, key)


def test_the_mcp_tool_asks_for_no_key():
    from kompany.interfaces.mcp_tools.governance_credentials import TOOLS

    tool = next(t for t in TOOLS if t.name == "kompany_rotate_credential_key")
    assert "new_vault_key" not in json.dumps(tool.inputSchema)
    assert "kompany vault rotate-key" in tool.description


def test_the_settings_page_has_no_key_field_and_names_the_command():
    page = (REPO / "kompany" / "src" / "kompany" / "web_ui" / "settings.html").read_text()
    assert 'id="cr-newkey"' not in page and 'id="cr-rotate"' not in page
    assert "/credentials/rotate-key" not in page and "new_vault_key" not in page
    note = re.search(r'id="cr-rotation-note"[^>]*>(.*?)</div>', page, re.S).group(1)
    assert re.sub(r"<[^>]+>", "", note).strip() == WEB_ROTATION_NOTE


def test_the_dashboard_card_has_no_key_field_and_names_the_command():
    card = (REPO / "board-ui" / "src" / "panes" / "settings" / "CredentialsCard.tsx").read_text()
    client = (REPO / "board-ui" / "src" / "api" / "client.ts").read_text()
    assert "rotateCredentialKey" not in card + client and "new_vault_key" not in client
    joined = "".join(re.findall(r"'([^']*)'", card[card.index("ROTATION_NOTE ="):card.index("export function CredentialsCard")]))
    assert joined == WEB_ROTATION_NOTE


def test_the_text_names_both_commands():
    assert "`kompany vault rotate-key`" in ROTATION_COMMAND_TEXT
    assert "`kompany vault rotate-key --compromised`" in ROTATION_COMMAND_TEXT
    assert ROTATION_COMMAND_TEXT.endswith("Nothing was changed")

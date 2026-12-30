"""The command-line restore (design v9, section 9): order, raw copy, mark, lock checks.

Every restore here runs ``kompany restore`` in its own process, as a person
would, with no other Kompany program on the data folder.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

CLI = [sys.executable, "-c", "import sys; from kompany.interfaces.cli import app; sys.argv[0] = 'kompany'; app()"]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_INSTALLATION_ROLE_FILE", str(tmp_path / "norole"))
    monkeypatch.setenv("KOMPANY_VAULT_KEY", Fernet.generate_key().decode())
    data = Path(os.environ["KOMPANY_DATA_DIR"])
    setup = textwrap.dedent('''
        import json
        from kompany.core.engine import KompanyEngine
        e = KompanyEngine(); e.initialize_company("Example Co", 1.0)
        e.credentials.set("openai_api_key", "example-key-1")
        e.db.execute("INSERT INTO company_config (key, value, updated_at) VALUES ('example_marker', 'in-backup', datetime('now'))")
        e.db.commit()
        b = e.create_backup(label="example")
        e.db.execute("UPDATE company_config SET value = 'live' WHERE key = 'example_marker'")
        e.db.commit()
        print(json.dumps(b))
    ''')
    out = subprocess.run([sys.executable, "-c", setup], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return data, json.loads(out.stdout.strip().splitlines()[-1])


def _restore(*args, env=None):
    return subprocess.run(CLI + ["restore", *args, "--json"], capture_output=True, text=True, timeout=300,
                          env=env)


def _marker(data: Path) -> str | None:
    conn = sqlite3.connect(str(data / "kompany.db"))
    try:
        row = conn.execute("SELECT value FROM company_config WHERE key = 'example_marker'").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_a_command_line_restore_restores_and_keeps_the_files_as_they_were(folder):
    data, backup = folder
    inode = os.stat(data / "kompany.db").st_ino
    out = _restore(backup["id"])
    assert out.returncode == 0, out.stdout + out.stderr
    result = json.loads(out.stdout)
    assert result["restored"] is True
    assert _marker(data) == "in-backup"
    assert os.stat(data / "kompany.db").st_ino == inode  # written into the same file
    assert not (data / ".kompany-restore-pending.json").exists()
    raw = Path(result["raw_copy"])
    assert raw.parent == data / "backups" and raw.name.startswith("raw-")
    assert stat.S_IMODE(raw.stat().st_mode) == 0o700
    manifest = json.loads((raw / "manifest.json").read_text())
    assert {f["name"] for f in manifest["files"]} >= {"kompany.db"}
    for f in manifest["files"]:
        assert stat.S_IMODE((raw / f["name"]).stat().st_mode) == 0o600
    # The raw copy is not a backup in the list.
    listing = subprocess.run(CLI + ["backups", "--json"], capture_output=True, text=True, timeout=120)
    assert raw.name not in listing.stdout

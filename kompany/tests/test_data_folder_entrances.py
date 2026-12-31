"""New data folders are 0700 at every entrance that can create them first (round 3 point 7, A8).

An existing folder keeps its mode.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest


# --- new data folders are 0700 at every entrance ----------------------------------------------

@pytest.fixture
def umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_installing_the_systemd_service_first_makes_the_data_folder_0700(umask_022, tmp_path, monkeypatch):
    from kompany.core import daemon_ops

    monkeypatch.setattr(daemon_ops.sys, "platform", "linux")
    monkeypatch.setattr(daemon_ops, "SYSTEMD_UNIT_PATH", tmp_path / "unit" / "kompany-daemon.service")
    (tmp_path / "unit").mkdir()
    monkeypatch.setattr(daemon_ops, "_run_systemctl", lambda args: {"ok": True, "returncode": 0, "error": None})
    data = tmp_path / "d1"
    daemon_ops.install_systemd(data)
    assert _mode(data) == 0o700


def test_installing_the_launchd_agent_first_makes_the_data_folder_0700(umask_022, tmp_path, monkeypatch):
    from kompany.core import daemon_ops

    monkeypatch.setattr(daemon_ops.sys, "platform", "darwin")
    monkeypatch.setattr(daemon_ops, "_plist_path", lambda: tmp_path / "LaunchAgents" / "com.kompany.daemon.plist")
    monkeypatch.setattr(daemon_ops, "_run_launchctl", lambda args: {"ok": True, "returncode": 0, "error": None})
    data = tmp_path / "d2"
    daemon_ops.install_launchd(data)
    assert _mode(data) == 0o700


def test_writing_the_old_vault_key_file_first_makes_the_data_folder_0700(umask_022, tmp_path):
    from cryptography.fernet import Fernet

    from kompany.state import vault_keys

    data = tmp_path / "d3"
    vault_keys._write_vault_key_to_file(Fernet.generate_key().decode(), data)
    assert _mode(data) == 0o700


def test_saving_the_update_state_first_makes_the_data_folder_0700(umask_022, tmp_path):
    from kompany.core.updater.state import UpdateState, save_state

    data = tmp_path / "d4"
    save_state(data, UpdateState())
    assert _mode(data) == 0o700


def test_publishing_the_discovery_file_first_makes_the_data_folder_0700(umask_022, tmp_path):
    from kompany.interfaces import mcp_proxy

    data = tmp_path / "d5"
    mcp_proxy.write_discovery_file(8000, data_dir=data)
    assert _mode(data) == 0o700


def test_an_existing_0755_data_folder_keeps_its_mode(umask_022, tmp_path):
    from kompany.core.updater.state import UpdateState, save_state

    data = tmp_path / "d6"
    data.mkdir(mode=0o755)
    save_state(data, UpdateState())
    assert _mode(data) == 0o755



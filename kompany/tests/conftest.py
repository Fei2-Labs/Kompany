"""Shared test fixtures.

Environment isolation: ``KompanySettings.load(None)`` resolves the
founder's real ``<data_dir>/config.yaml`` (06-12 fix), so without this
guard the suite would read whatever ``~/.kompany/config.yaml`` or an
exported ``KOMPANY_DATA_DIR`` happens to contain on the developer's
machine — flaky, and a test could accidentally touch real company data.
Every test gets a throwaway data dir unless it explicitly overrides.
"""

from __future__ import annotations

import threading
import time

import pytest


def _loopback_test_client() -> None:
    """Test HTTP clients talk to the engine on this machine by default.

    Without a dashboard token the API only answers requests whose Host is a
    local name, so the client default ``http://testserver`` becomes
    ``http://127.0.0.1``. A test that passes ``base_url`` keeps its own.
    Done at import time: several test modules build their client at import.
    """
    from starlette.testclient import TestClient

    original = TestClient.__init__

    def init(self, app, base_url="http://127.0.0.1", *args, **kwargs):
        original(self, app, base_url, *args, **kwargs)

    TestClient.__init__ = init


_loopback_test_client()


@pytest.fixture(autouse=True)
def _isolated_kompany_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "kompany-data"))
    # The workspace list and the computer-wide login note live next to each
    # other; each test gets its own, never the real ones.
    monkeypatch.setenv("KOMPANY_WORKSPACES_FILE", str(tmp_path / "workspaces" / "workspaces.json"))
    # The login scan always looks at the default folder ~/.kompany as well.
    monkeypatch.setenv("HOME", str(tmp_path / "test-home"))
    # Tests never read a real keychain (tests that need one use a fake).
    monkeypatch.setenv("KOMPANY_VAULT_KEYCHAIN", "off")
    # Never reach a running engine or pick up real secrets from the shell:
    # these would route MCP calls to another server or change who may log in.
    for name in (
        "KOMPANY_REMOTE_URL",
        "KOMPANY_REMOTE_TOKEN",
        "WEB_DASHBOARD_TOKEN",
        "KOMPANY_MCP_TOKEN",
        "MOBILE_REMOTE_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "KOMPANY_ALLOWED_HOSTS",
        "KOMPANY_ALLOW_OPEN_BIND",
        "KOMPANY_BIND_HOST",
        "KOMPANY_CORS_ORIGINS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _wait_for_boot_doctor_thread():
    """Let the engine's boot doctor thread finish before the next test.

    ``KompanyEngine.start()`` runs the boot doctor on a daemon thread named
    ``kompany-doctor``, and ``stop()`` does not join it.  A following CLI test
    inside the same pytest process can then see it via
    ``threading.active_count()`` and refuse restore/vault commands with
    "other threads run in this program".  Wait a bounded time for that
    thread only; the guard itself stays unchanged.
    """
    yield
    deadline = time.monotonic() + 15.0
    while True:
        alive = [
            t for t in threading.enumerate()
            if t is not threading.main_thread() and t.is_alive() and t.name == "kompany-doctor"
        ]
        if not alive:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        alive[0].join(min(remaining, 0.5))


@pytest.fixture(autouse=True)
def _no_restart_mark_between_tests():
    """A restore marks the whole process until restart; each test is its own 'process'."""
    yield
    try:  # (absent in older sources, when this test folder runs against them)
        from kompany.core import maintenance
        from kompany.core.restart_needed import _reset_for_tests
    except ImportError:
        return
    _reset_for_tests()
    maintenance._reset_for_tests()

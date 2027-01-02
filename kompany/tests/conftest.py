"""Shared test fixtures.

Offline isolation: tests run through ``scripts/run-tests.sh``, which starts
pytest in an independent network namespace, a temporary HOME and an
allowlisted environment with fake agent CLIs.  The fixtures here add the
per-test guards: clear every model-provider token and address, keep the data
directory and HOME temporary, and fail a test that reaches for a non-loopback
address or host name.

``KompanySettings.load(None)`` resolves the founder's real
``<data_dir>/config.yaml``, so without this guard the suite would read
whatever ``~/.kompany/config.yaml`` or an exported ``KOMPANY_DATA_DIR``
happens to contain on the developer's machine — flaky, and a test could
accidentally touch real company data.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR.parent))

from tests import _isolation  # noqa: E402

if not _isolation.configured_online():
    _isolation.install_network_guard()


_PERSISTENT_BACKGROUND_THREADS: set[threading.Thread] = set()


@pytest.fixture(scope="session", autouse=True)
def _offline_isolation_self_check():
    """Fail closed when the launcher's isolation is missing or broken."""
    if _isolation.configured_online():
        return
    problems = _isolation.isolation_problems()
    if problems:
        raise RuntimeError(
            "tests are not isolated; run them through ./scripts/run-tests.sh: "
            + "; ".join(problems)
        )


@pytest.fixture(autouse=True)
def _offline_network_guard(request):
    """Fail a test that attempts DNS or a non-loopback connection."""
    if _isolation.configured_online():
        yield
        return
    _isolation.begin_test(request.node.nodeid)
    yield
    violations = _isolation.end_test()
    if violations:
        pytest.fail(_isolation.format_violations(request.node.nodeid, violations))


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
    # Start every test without model-provider or service tokens and addresses.
    # The launcher already clears the environment; this also covers tests run
    # against older sources or a direct container without the launcher.
    if not _isolation.configured_online():
        for name in list(os.environ):
            if _isolation.is_provider_env(name):
                monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path / "kompany-data"))
    # The workspace list and the computer-wide login note live next to each
    # other; each test gets its own, never the real ones.
    monkeypatch.setenv("KOMPANY_WORKSPACES_FILE", str(tmp_path / "workspaces" / "workspaces.json"))
    # The login scan always looks at the default folder ~/.kompany as well.
    test_home = tmp_path / "test-home"
    test_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(test_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(test_home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(test_home / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(test_home / ".cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(test_home / ".local" / "state"))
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
def _wait_for_background_threads():
    """Let background threads finish before the next test.

    Some tests start engine workers, a boot doctor thread, or small HTTP
    servers. A following CLI test in the same pytest process can then see a
    live thread via ``threading.active_count()`` and refuse restore or vault
    commands with "other threads run in this program". Wait a bounded time
    (15 s) for every non-main thread to exit; the guard itself is unchanged.
    A thread that outlives the wait is remembered so later tests do not wait
    on it again.
    """
    yield
    deadline = time.monotonic() + 15.0
    while True:
        alive = [
            t for t in threading.enumerate()
            if t is not threading.main_thread() and t.is_alive()
            and t not in _PERSISTENT_BACKGROUND_THREADS
        ]
        if not alive:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _PERSISTENT_BACKGROUND_THREADS.update(alive)
            return
        alive[0].join(min(remaining, 0.25))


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

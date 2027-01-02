"""Protection tests for the offline test sandbox itself.

These prove that the launcher and conftest keep a test run away from the
network, host services and the real home directory, and that failures are
loud (non-zero exit or a failing test naming host, port and test).
"""

from __future__ import annotations

import os
import pwd
import shutil
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests import _isolation

KOMPANY_DIR = Path(__file__).resolve().parents[1]
LAUNCHER = KOMPANY_DIR / "scripts" / "run-tests.sh"

_EXTERNAL_CONNECT = """
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(3)
try:
    s.connect((sys.argv[1], int(sys.argv[2])))
except OSError as exc:
    print(type(exc).__name__)
    sys.exit(0)
print("connected")
sys.exit(1)
"""

_DNS_LOOKUP = """
import socket, sys
try:
    socket.getaddrinfo(sys.argv[1], int(sys.argv[2]))
except OSError as exc:
    print(type(exc).__name__)
    sys.exit(0)
print("resolved")
sys.exit(1)
"""

_SUBPROCESS_CONNECT = """
import subprocess, sys
child = [sys.executable, "-c", sys.argv[1], "192.0.2.1", "443"]
result = subprocess.run(child)
sys.exit(0 if result.returncode == 0 else 1)
"""


def _run_python(code: str, *args: str, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_environment_is_allowlisted_and_secret_free():
    unexpected = sorted(set(_isolation.IMPORT_ENV) - _isolation.ALLOWED_STARTUP_ENV)
    assert unexpected == [], f"unexpected environment variables: {unexpected}"
    leaked = sorted(name for name in _isolation.IMPORT_ENV if _isolation.is_provider_env(name))
    assert leaked == [], f"provider environment leaked: {leaked}"
    assert "KOMPANY_TEST_ONLINE" not in _isolation.IMPORT_ENV
    assert "KOMPANY_TEST_ONLINE" not in _isolation.ALLOWED_STARTUP_ENV
    home = Path(_isolation.IMPORT_ENV["HOME"])
    tmpdir = Path(_isolation.IMPORT_ENV["TMPDIR"])
    assert home.is_dir()
    home.resolve().relative_to(tmpdir.resolve())


def test_environment_is_isolated():
    assert _isolation.isolation_problems() == []


def test_fake_cli_commands_are_first_on_path():
    fake_bin = Path(os.environ["KOMPANY_TEST_FAKE_BIN"])
    for name in _isolation.FAKE_COMMANDS:
        found = shutil.which(name)
        assert found == str(fake_bin / name), f"{name} resolved to {found}"
        result = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=5)
        assert result.returncode != 0
        assert "fake" in result.stderr


def test_source_tree_is_read_only():
    probe = KOMPANY_DIR / ".write-probe"
    with pytest.raises(OSError):
        with open(probe, "x", encoding="utf-8"):
            pass
    assert not probe.exists()


def test_host_sockets_are_hidden():
    assert not Path("/run/docker.sock").exists()
    assert list(Path("/run").iterdir()) == []


def test_loopback_connect_is_allowed():
    server = socket.create_server(("127.0.0.1", 0))
    try:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
    finally:
        server.close()


def test_external_ip_connect_fails():
    result = _run_python(_EXTERNAL_CONNECT, "192.0.2.1", "443")
    assert result.returncode == 0, result.stdout + result.stderr


def test_dns_lookup_fails():
    result = _run_python(_DNS_LOOKUP, "example.invalid", "443")
    assert result.returncode == 0, result.stdout + result.stderr


def test_subprocess_connect_fails():
    result = _run_python(_SUBPROCESS_CONNECT, textwrap.dedent(_EXTERNAL_CONNECT))
    assert result.returncode == 0, result.stdout + result.stderr


def test_host_temp_port_is_not_reachable():
    port_text = os.environ["KOMPANY_TEST_HOST_PORT"]
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.settimeout(3)
    try:
        with pytest.raises(OSError):
            client.connect(("127.0.0.1", int(port_text)))
    finally:
        client.close()


def test_host_tmp_is_hidden():
    marker = os.environ.get("KOMPANY_TEST_HOST_TMP_MARKER")
    if marker:
        assert not Path(marker).exists(), "host /tmp marker is visible"
        return
    assert sorted(Path("/tmp").iterdir()) == [Path(os.environ["TMPDIR"]).resolve()]


def test_reading_real_home_fails():
    marker = os.environ["KOMPANY_TEST_HOST_HOME_MARKER"]
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert marker.startswith(str(real_home))
    assert not Path(marker).exists(), "real home marker is visible"
    for hidden in (".kompany", ".claude", ".codex", ".config/gh"):
        assert not (real_home / hidden).exists(), f"real home path is visible: {hidden}"


def test_blocked_connections_fail_with_host_port_and_test_name(tmp_path):
    probe = tmp_path / "test_guard_probe.py"
    probe.write_text(
        textwrap.dedent(
            """
            import socket, urllib.request

            def test_guard_blocks_external():
                client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                client.settimeout(1)
                try:
                    client.connect(("192.0.2.1", 8443))
                except OSError:
                    pass
                finally:
                    client.close()
                try:
                    socket.getaddrinfo("example.invalid", 9443)
                except OSError:
                    pass
                try:
                    socket.gethostbyname("example.invalid")
                except OSError:
                    pass
                try:
                    socket.gethostbyname_ex("example.invalid")
                except OSError:
                    pass
                datagram = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    datagram.sendto(b"x", ("192.0.2.1", 5353))
                except OSError:
                    pass
                try:
                    datagram.sendmsg([b"x"], (), 0, ("192.0.2.1", 5354))
                except OSError:
                    pass
                finally:
                    datagram.close()
                try:
                    urllib.request.urlopen(
                        "https://example.invalid:9443/path?token=supersecret", timeout=1
                    )
                except Exception:
                    pass
            """
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest",
            "-p", "no:xdist", "-p", "no:cacheprovider",
            "-p", "tests.conftest",
            "-q", str(probe),
        ],
        cwd=str(KOMPANY_DIR),
        capture_output=True,
        text=True,
        timeout=60,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "blocked network access" in output
    assert "test_guard_blocks_external" in output
    assert "host=192.0.2.1 port=8443" in output
    assert "host=example.invalid port=9443" in output
    assert "host=example.invalid port=0" in output
    assert "host=192.0.2.1 port=5353" in output
    assert "host=192.0.2.1 port=5354" in output
    blocked_lines = [line for line in output.splitlines() if "blocked network access" in line]
    assert blocked_lines
    assert all("supersecret" not in line and "?token" not in line for line in blocked_lines)


def test_missing_isolation_tool_exits_non_zero(tmp_path):
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    env = dict(os.environ)
    env.pop("OFFLINE_TEST", None)
    env["PATH"] = str(empty_bin)
    result = subprocess.run(
        ["/bin/bash", str(LAUNCHER)],
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
    )
    assert result.returncode != 0
    assert "bubblewrap" in result.stderr or "bwrap" in result.stderr

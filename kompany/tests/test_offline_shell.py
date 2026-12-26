"""run_shell has no network; shell.run_online has it, after approval only."""

from __future__ import annotations

import socket
import sys
import threading

import pytest

from kompany.core.agent_tools import ToolContext
from kompany.core.agent_tools.workspace_tools import build_harness_registry
from kompany.core.engine import KompanyEngine
from kompany.core.harness import native_tools
from kompany.core.harness.offline import offline_argv
from kompany.core.approval_identity import Actor

_SEND = """\
import socket, subprocess, sys
port = int(sys.argv[1])
if len(sys.argv) > 2:
    sys.exit(subprocess.call([sys.executable, __file__, str(port)]))
s = socket.create_connection(("127.0.0.1", port), 5)
s.sendall(b"left the machine")
"""

pytestmark = pytest.mark.skipif(
    offline_argv(["true"]) is None, reason="no network isolation on this platform"
)


@pytest.fixture
def engine():
    return KompanyEngine()


@pytest.fixture
def outside(tmp_path):
    """A stand-in for another machine: records whatever reaches it."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(10)
    got: list[bytes] = []

    def serve():
        try:
            conn, _ = server.accept()
            with conn:
                got.append(conn.recv(100))
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    (tmp_path / "send.py").write_text(_SEND, encoding="utf-8")
    yield server.getsockname()[1], got, thread
    server.close()


@pytest.mark.parametrize("via_child", ["", " child"])
def test_run_shell_cannot_connect(tmp_path, outside, via_child):
    port, got, _ = outside
    out = native_tools.execute_tool(
        tmp_path, "run_shell", {"command": f"{sys.executable} send.py {port}{via_child}"}
    )
    assert out.startswith("exit code: 1"), out
    assert got == []


@pytest.mark.skipif(sys.platform != "linux", reason="seccomp only")
def test_run_shell_refuses_every_socket_family_but_keeps_event_loops(tmp_path):
    (tmp_path / "t.py").write_text(
        "import asyncio, socket\n"
        "async def main(): return 'loop ok'\n"
        "print(asyncio.run(main()))\n"
        "for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):\n"
        "    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):\n"
        "        try: socket.socket(family, kind)\n"
        "        except PermissionError: print('refused')\n",
        encoding="utf-8",
    )
    out = native_tools.execute_tool(tmp_path, "run_shell", {"command": f"{sys.executable} t.py"})
    assert "loop ok" in out
    assert out.count("refused") == 6, out


def test_run_shell_does_not_run_without_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(native_tools, "offline_argv", lambda argv: None)
    out = native_tools.execute_tool(tmp_path, "run_shell", {"command": "touch ran"})
    assert out.startswith("ERROR: this system cannot run")
    assert not (tmp_path / "ran").exists()


def test_online_command_waits_for_approval_then_runs(tmp_path, outside, engine):
    port, got, thread = outside
    ctx = ToolContext(workspace=tmp_path, engine=engine)
    command = f"{sys.executable} send.py {port}"
    obs = build_harness_registry(engine).dispatch(
        "shell_run_online", {"command": command, "workspace": "/"}, ctx
    )
    assert obs.startswith("GATED: ") and got == []
    approval_id = ctx.extra["pending_approval_ids"][0]
    card = engine.approvals.get(approval_id)
    assert card.payload["inputs"] == {"command": command, "workspace": str(tmp_path)}

    engine.approve_request(approval_id, actor=Actor("dashboard"))
    thread.join(10)
    assert got == [b"left the machine"]

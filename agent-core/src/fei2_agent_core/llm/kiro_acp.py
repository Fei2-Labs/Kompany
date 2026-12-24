"""Kiro ACP provider — JSON-RPC over stdin/stdout of `kiro-cli acp`.

Kiro must never run its own tools: they would execute inside ``complete()`` and bypass any
host approval gate. So the process is started without ``--trust-all-tools``, with an empty
trust set (``--trust-tools=``), as a tool-less agent (``keel-locked``: no tools, nothing
auto-allowed, no MCP servers or hooks) defined in a private temp dir that is also the process
and session cwd, so neither global nor workspace agent settings apply; every
``session/request_permission`` is rejected, any other request from the agent is refused, and a
tool-call notification aborts the call.

Ported from Keel (keel-core ``core/kiro_acp.py``, issue #167 phase 4) after three security
review rounds; the lockdown above is deliberate and must not be weakened. Two kernel
adaptations, both conventions of this package: the kiro-cli child gets the scrubbed CLI
environment (:func:`~fei2_agent_core.llm.cli_env.cli_child_env` — its login is file-based,
so it needs no auth variables, and no host secret reaches the subprocess), and
``ProviderRequest.timeout_seconds`` bounds a call.

No native tool use (``supports_native_tools = False``): a host that wants tool calls embeds
the tool schemas in the prompt and parses the reply itself. Keeps one persistent ACP
process + session across calls.
"""
from __future__ import annotations

import json
import select
import subprocess
import tempfile
import time
from pathlib import Path

from .. import __version__ as _CORE_VERSION
from .cli_env import cli_child_env
from .types import ProviderRequest, ProviderResponse, Usage

RPC_TIMEOUT_SECONDS = 120

LOCKED_AGENT = "keel-locked"
LOCKED_AGENT_CONFIG = {
    "name": LOCKED_AGENT,
    "description": "Answers in text; every tool call goes through the host's approval gate instead.",
    "tools": [], "allowedTools": [], "toolsSettings": {}, "mcpServers": {}, "hooks": {},
}
TOOL_UPDATES = ("tool_call", "tool_call_update", "ToolCall", "ToolCallUpdate")


class KiroSessionError(RuntimeError):
    """The ACP process started but did not hand back a session."""


class KiroToolAttempt(RuntimeError):
    """Kiro tried to use one of its own tools, which no host may allow (it would skip approval)."""


class KiroAcpProvider:
    name = "kiro-acp"
    supports_native_tools = False

    def __init__(self, kiro_bin: str = "kiro-cli", kiro_model: str | None = None):
        self.kiro_bin = kiro_bin
        self.kiro_model = kiro_model
        self._proc = None
        self._session_id = ""
        self._rpc_id = 0
        self._home: tempfile.TemporaryDirectory | None = None
        self.denied_permissions: list[dict] = []  # session/request_permission asks, all rejected

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        try:
            self._ensure_session()
            if not self._session_id:
                raise KiroSessionError("Kiro ACP session failed.")
            # Fire prompt RPC without waiting — chunks arrive before the response
            self._rpc_id += 1
            prompt_rpc_id = self._rpc_id
            req = json.dumps({"jsonrpc": "2.0", "id": prompt_rpc_id, "method": "session/prompt", "params": {
                "sessionId": self._session_id,
                "prompt": [{"type": "text", "text": request.prompt}],
            }})
            self._proc.stdin.write(req + "\n")
            self._proc.stdin.flush()
            text = self._drain_response(prompt_rpc_id, timeout=request.timeout_seconds or RPC_TIMEOUT_SECONDS)
        except Exception:
            self._proc = None
            self._session_id = ""
            raise
        return ProviderResponse(text=text, usage=Usage(), model=request.model or self.kiro_model or "kiro")

    def complete_with_tools(self, request: ProviderRequest) -> ProviderResponse:
        raise ValueError("kiro-acp has no native tool use; embed tools in the prompt and call complete()")

    def _ensure_session(self):
        if self._proc and self._proc.poll() is None and self._session_id:
            return
        if self._proc:
            try:
                self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.kill()
            except Exception:
                pass
        home = self._locked_home()
        args = self.launch_args()
        self._proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, cwd=home,
            env=cli_child_env("kiro"),  # no host secret reaches the kiro-cli subprocess
        )
        self._rpc_id = 0
        self._send("initialize", {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "fei2-agent-core", "title": "fei2-agent-core", "version": _CORE_VERSION},
        })
        result = self._send("session/new", {"cwd": home, "mcpServers": []})
        self._session_id = result.get("sessionId", "") if isinstance(result, dict) else ""

    def launch_args(self) -> list[str]:
        """Never `--trust-all-tools`; an explicitly empty trust set; the tool-less locked agent."""
        args = [self.kiro_bin, "acp", "--agent", LOCKED_AGENT, "--trust-tools="]
        if self.kiro_model:
            args.extend(["--model", self.kiro_model])
        return args

    def _locked_home(self) -> str:
        """A private dir holding the tool-less agent; used as cwd so Kiro finds it as a local agent."""
        if self._home is None:
            self._home = tempfile.TemporaryDirectory(prefix="kiro-acp-")
            agents = Path(self._home.name) / ".kiro" / "agents"
            agents.mkdir(parents=True)
            (agents / f"{LOCKED_AGENT}.json").write_text(json.dumps(LOCKED_AGENT_CONFIG), encoding="utf-8")
        return self._home.name

    def _write(self, message: dict) -> None:
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()

    def _on_agent_message(self, msg: dict) -> None:
        """Answer requests the agent makes of us (we grant nothing) and refuse tool activity."""
        method = msg.get("method")
        if method is None:
            return
        if "id" in msg:
            if method == "session/request_permission":
                options = (msg.get("params") or {}).get("options") or []
                reject = next((o for o in sorted(options, key=lambda o: o.get("kind") != "reject_once")
                               if str(o.get("kind", "")).startswith("reject")), None)
                self.denied_permissions.append(msg.get("params") or {})
                outcome = {"outcome": "selected", "optionId": reject["optionId"]} if reject else {"outcome": "cancelled"}
                self._write({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": outcome}})
            else:  # fs/*, terminal/*, ...: we advertise no capabilities
                self._write({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "not supported by this host"}})
            return
        params = msg.get("params") or {}
        update = params.get("update", params)
        if (update.get("sessionUpdate") or "") in TOOL_UPDATES:
            self._proc.kill()
            raise KiroToolAttempt("Kiro tried to use its own tools; tools only run through the host's approval gate.")

    def _send(self, method: str, params: dict) -> dict | None:
        self._rpc_id += 1
        target_id = self._rpc_id
        self._write({"jsonrpc": "2.0", "id": target_id, "method": method, "params": params})
        deadline = time.time() + RPC_TIMEOUT_SECONDS
        while time.time() < deadline:
            if select.select([self._proc.stdout], [], [], 0.5)[0]:
                line = self._proc.stdout.readline().strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == target_id and "method" not in msg:
                    if "error" in msg:
                        raise RuntimeError(msg["error"].get("message", "ACP error"))
                    return msg.get("result")
                self._on_agent_message(msg)
        return None

    def _drain_response(self, prompt_rpc_id: int, timeout: float = RPC_TIMEOUT_SECONDS) -> str:
        """Read chunks until the prompt RPC response arrives."""
        parts: list[str] = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            if select.select([self._proc.stdout], [], [], 2.0)[0]:
                line = self._proc.stdout.readline().strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # RPC response = streaming is done
                if msg.get("id") == prompt_rpc_id and "method" not in msg:
                    break
                self._on_agent_message(msg)
                if "method" in msg and "id" not in msg:
                    update = msg.get("params", {}).get("update", msg.get("params", {}))
                    kind = update.get("sessionUpdate") or ""
                    if kind in ("agent_message_chunk", "AgentMessageChunk"):
                        text = update.get("content", {}).get("text", "")
                        if text:
                            parts.append(text)
        return "".join(parts)

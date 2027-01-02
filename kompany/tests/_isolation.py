"""Offline test isolation helpers.

The test launcher (``scripts/run-tests.sh``) starts pytest inside an
independent network namespace, a temporary HOME and an allowlisted
environment.  This module carries the second layer used by ``conftest.py``:
it checks that the launcher's guarantees are really in place and fails tests
that try to use a non-loopback address or look up a host name.
"""

from __future__ import annotations

import errno
import ipaddress
import os
import pwd
import shutil
import socket
import threading
from pathlib import Path

# Environment as it was when pytest started, before any per-test fixture ran.
IMPORT_ENV: dict[str, str] = dict(os.environ)

FAKE_COMMANDS = ("claude", "codex", "opencode", "gh")

# Names the offline launcher may pass into pytest. Everything else is dropped.
ALLOWED_STARTUP_ENV = frozenset({
    "PATH",
    "HOME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
    "TZ",
    "TERM",
    "NO_COLOR",
    "USER",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONNOUSERSITE",
    "PYTHONUNBUFFERED",
    # Added by pytest itself after the launcher's clean environment.
    "PYTEST_VERSION",
    # Standard shell variables added by bash after a clean environment.
    "PWD",
    "SHLVL",
    "_",
    "OLDPWD",
    "KOMPANY_TEST_ISOLATED",
    "KOMPANY_TEST_SANDBOX",
    "KOMPANY_TEST_FAKE_BIN",
    "KOMPANY_TEST_HOST_PORT",
    "KOMPANY_TEST_HOST_HOME_MARKER",
    "KOMPANY_TEST_HOST_TMP_MARKER",
})

# Token or address environment variables of model providers and model services.
PROVIDER_ENV_PREFIXES = (
    "ANTHROPIC_",
    "OPENAI_",
    "CLAUDE_",
    "GEMINI_",
    "GOOGLE_",
    "GLM_",
    "ZHIPU_",
    "KIMI_",
    "MOONSHOT_",
    "DEEPSEEK_",
    "OPENROUTER_",
    "GROQ_",
    "MISTRAL_",
    "COHERE_",
    "XAI_",
    "PERPLEXITY_",
    "TOGETHER_",
    "FIREWORKS_",
    "CEREBRAS_",
    "OLLAMA_",
    "AZURE_OPENAI_",
    "VERTEX_",
    "BEDROCK_",
    "AWS_",
    "CUSTOM_LLM_",
    "TAVILY_",
    "KOMPANY_MODEL_",
    "KOMPANY_ANTHROPIC_",
    "KOMPANY_OPENAI_",
    "KOMPANY_GEMINI_",
    "KOMPANY_GLM_",
    "KOMPANY_KIMI_",
    "KOMPANY_CUSTOM_",
    "KOMPANY_CREDENTIAL_BROKER_",
    "KOMPANY_BROWSER_CDP_",
    "KOMPANY_EMAIL_",
    "KOMPANY_VAULT_",
    "TELEGRAM_",
    "SLACK_",
)

SENSITIVE_ENV_NAMES = frozenset({
    "INTAKE_TOKEN",
    "MOBILE_REMOTE_TOKEN",
    "WEB_DASHBOARD_TOKEN",
    "KOMPANY_REMOTE_URL",
    "KOMPANY_REMOTE_TOKEN",
    "KOMPANY_MCP_TOKEN",
    "KOMPANY_ALLOWED_HOSTS",
    "KOMPANY_ALLOW_OPEN_BIND",
    "KOMPANY_BIND_HOST",
    "KOMPANY_CORS_ORIGINS",
    "REMOTE_REPLAY_TTL_SECONDS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
})

# Per-test variables owned by the fixtures; never scrubbed as provider state.
TEST_OWNED_ENV = frozenset({
    "KOMPANY_DATA_DIR",
    "KOMPANY_WORKSPACES_FILE",
    "KOMPANY_VAULT_KEYCHAIN",
})


def configured_online() -> bool:
    """True only for scripts/run-online-tests.sh, which sets the switch.

    The offline launcher starts pytest from a clean environment that never
    contains KOMPANY_TEST_ONLINE, so an ambient value cannot bypass isolation.
    """
    return os.environ.get("KOMPANY_TEST_ONLINE") == "1"


def is_provider_env(name: str) -> bool:
    """True for model-provider or model-service credentials and addresses."""
    if name in TEST_OWNED_ENV or name.startswith("KOMPANY_TEST_"):
        return False
    if name in SENSITIVE_ENV_NAMES:
        return True
    upper = name.upper()
    return any(upper.startswith(prefix) for prefix in PROVIDER_ENV_PREFIXES)


def _route_line_count(path: str = "/proc/net/route") -> int:
    try:
        with open(path, encoding="utf-8") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return -1


def isolation_problems(env: dict[str, str] | None = None) -> list[str]:
    """Return what is wrong with the offline sandbox; empty means protected."""
    env = os.environ if env is None else env
    problems: list[str] = []

    try:
        with open("/proc/net/dev", encoding="utf-8") as fh:
            dev_lines = fh.read().splitlines()[2:]
        interfaces = sorted(
            line.split(":", 1)[0].strip() for line in dev_lines if line.strip()
        )
    except OSError as exc:
        problems.append(f"cannot list network interfaces: {exc}")
    else:
        if interfaces != ["lo"]:
            problems.append(f"network namespace has non-loopback interfaces: {interfaces}")

    routes = _route_line_count()
    if routes < 0:
        problems.append("cannot read /proc/net/route")
    elif routes > 1:
        problems.append("network namespace has an external route")

    try:
        run_entries = sorted(os.listdir("/run"))
    except OSError as exc:
        problems.append(f"cannot check /run: {exc}")
    else:
        if run_entries or Path("/run/docker.sock").exists():
            problems.append(f"host sockets under /run are visible: {run_entries}")

    repo_dir = Path(__file__).resolve().parents[2]
    kompany_dir = repo_dir / "kompany"
    for path in (repo_dir, kompany_dir):
        if not path.is_dir():
            problems.append(f"source tree is not visible: {path}")
        elif os.access(path, os.W_OK):
            problems.append(f"source tree is writable: {path}")

    home = Path(env.get("HOME", ""))
    tmpdir = Path(env.get("TMPDIR", ""))
    if not home.is_dir():
        problems.append(f"HOME is not a directory: {home}")
    if not tmpdir.is_dir():
        problems.append(f"TMPDIR is not a directory: {tmpdir}")
    if home.is_dir() and tmpdir.is_dir():
        try:
            home.resolve().relative_to(tmpdir.resolve())
        except ValueError:
            problems.append(f"HOME is not under TMPDIR: {home}")

    try:
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        real_home = Path("")
    if real_home != Path(""):
        if home.is_dir() and real_home == home.resolve():
            problems.append(f"HOME is the host home directory: {real_home}")
        if not real_home.is_dir():
            problems.append(f"real home path is missing: {real_home}")
        else:
            for hidden in (".kompany", ".claude", ".codex", ".config/gh"):
                if (real_home / hidden).exists():
                    problems.append(f"real home path is visible: {hidden}")
        home_marker = env.get("KOMPANY_TEST_HOST_HOME_MARKER", "")
        if not home_marker:
            problems.append("host home marker is not set")
        elif Path(home_marker).exists():
            problems.append("real HOME marker is visible")

    tmp_marker = env.get("KOMPANY_TEST_HOST_TMP_MARKER", "")
    if tmp_marker:
        if Path(tmp_marker).exists():
            problems.append("host /tmp marker is visible")
    elif tmpdir.is_dir():
        try:
            tmp_entries = sorted(Path("/tmp").iterdir())
        except OSError as exc:
            problems.append(f"cannot check /tmp: {exc}")
        else:
            if [str(path) for path in tmp_entries] != [str(tmpdir)]:
                problems.append(f"/tmp is not hidden: {[path.name for path in tmp_entries]}")

    fake_bin = env.get("KOMPANY_TEST_FAKE_BIN", "")
    for name in FAKE_COMMANDS:
        expected = str(Path(fake_bin) / name) if fake_bin else ""
        found = shutil.which(name, path=env.get("PATH", ""))
        if not expected or found != expected:
            problems.append(f"fake command {name} is not first on PATH (found {found!r})")

    for name in sorted(env):
        if is_provider_env(name):
            problems.append(f"provider environment variable is set: {name}")
    return problems


# ---------------------------------------------------------------------------
# In-process network guard
# ---------------------------------------------------------------------------

_LOOPBACK_NAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
})

_lock = threading.Lock()
_violations: list[tuple[str, str, str, str]] = []
_current_test = ""
_guard_installed = False
_original_getaddrinfo = socket.getaddrinfo
_original_gethostbyname = socket.gethostbyname
_original_gethostbyname_ex = socket.gethostbyname_ex
_original_connect = socket.socket.connect
_original_connect_ex = socket.socket.connect_ex
_original_sendto = socket.socket.sendto
_original_sendmsg = socket.socket.sendmsg


class BlockedNetworkError(OSError):
    """Raised when a test tries to reach anything but loopback."""

    def __init__(self, host: str, port: str, operation: str, test: str):
        self.host = host
        self.port = port
        self.operation = operation
        self.test = test
        super().__init__(
            errno.ENETUNREACH,
            f"blocked {operation} in offline tests ({test or 'unknown test'}): host={host} port={port}",
        )


def _host_text(host: object) -> str:
    if host is None:
        return ""
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    text = str(host).strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text


def _safe_host(host: object) -> str:
    # Only the host is logged; never a path, query string or credential.
    text = _host_text(host)
    for marker in ("?", "#"):
        if marker in text:
            text = text.split(marker, 1)[0]
    return text


def _port_text(port: object) -> str:
    if port is None:
        return "0"
    if isinstance(port, bytes):
        port = port.decode("ascii", "replace")
    return str(port)


def _host_is_loopback(host: object) -> bool:
    text = _host_text(host)
    if not text:
        return True
    lower = text.lower().rstrip(".")
    if lower in _LOOPBACK_NAMES:
        return True
    candidate = lower.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    if address.is_loopback or address.is_unspecified:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(mapped and (mapped.is_loopback or mapped.is_unspecified))


def _record(host: object, port: object, operation: str) -> BlockedNetworkError:
    safe = _safe_host(host)
    port_text = _port_text(port)
    with _lock:
        test = _current_test
        _violations.append((safe, port_text, operation, test))
    return BlockedNetworkError(safe, port_text, operation, test)


def _guarded_getaddrinfo(host, port, *args, **kwargs):
    if not _host_is_loopback(host):
        raise _record(host, port, "dns")
    return _original_getaddrinfo(host, port, *args, **kwargs)


def _guarded_gethostbyname(hostname):
    if not _host_is_loopback(hostname):
        raise _record(hostname, 0, "dns")
    return _original_gethostbyname(hostname)


def _guarded_gethostbyname_ex(hostname):
    if not _host_is_loopback(hostname):
        raise _record(hostname, 0, "dns")
    return _original_gethostbyname_ex(hostname)


def _address_host_port(address):
    if isinstance(address, tuple) and len(address) >= 2:
        return address[0], address[1]
    return None, None


def _blocked_datagram(self, address, operation):
    if self.family not in (socket.AF_INET, socket.AF_INET6):
        return None
    host, port = _address_host_port(address)
    if host is None or _host_is_loopback(host):
        return None
    return _record(host, port, operation)


def _guarded_connect(self, address):
    blocked = _blocked_datagram(self, address, "connect")
    if blocked is not None:
        raise blocked
    return _original_connect(self, address)


def _guarded_connect_ex(self, address):
    blocked = _blocked_datagram(self, address, "connect")
    if blocked is not None:
        return errno.ENETUNREACH
    return _original_connect_ex(self, address)


def _find_datagram_address(args, kwargs):
    if "address" in kwargs:
        return kwargs["address"]
    for candidate in reversed(args):
        if isinstance(candidate, tuple) and len(candidate) >= 2:
            return candidate
    return None


def _guarded_sendto(self, data, *args, **kwargs):
    address = _find_datagram_address(args, kwargs)
    blocked = _blocked_datagram(self, address, "sendto") if address is not None else None
    if blocked is not None:
        raise blocked
    return _original_sendto(self, data, *args, **kwargs)


def _guarded_sendmsg(self, buffers, ancdata=(), flags=0, address=None):
    blocked = _blocked_datagram(self, address, "sendmsg") if address is not None else None
    if blocked is not None:
        raise blocked
    if address is None:
        return _original_sendmsg(self, buffers, ancdata, flags)
    return _original_sendmsg(self, buffers, ancdata, flags, address)


def install_network_guard() -> None:
    """Install the loopback-only socket guard once."""
    global _guard_installed
    if _guard_installed:
        return
    socket.getaddrinfo = _guarded_getaddrinfo
    socket.gethostbyname = _guarded_gethostbyname
    socket.gethostbyname_ex = _guarded_gethostbyname_ex
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex
    socket.socket.sendto = _guarded_sendto
    socket.socket.sendmsg = _guarded_sendmsg
    _guard_installed = True


def begin_test(nodeid: str) -> None:
    global _current_test
    with _lock:
        _current_test = nodeid
        _violations.clear()


def end_test() -> list[tuple[str, str, str, str]]:
    global _current_test
    with _lock:
        _current_test = ""
        return list(_violations)


def format_violations(nodeid: str, violations: list[tuple[str, str, str, str]]) -> str:
    seen: list[str] = []
    for host, port, operation, _test in violations:
        entry = f"host={host} port={port} operation={operation}"
        if entry not in seen:
            seen.append(entry)
    return f"blocked network access in {nodeid}: " + "; ".join(seen)

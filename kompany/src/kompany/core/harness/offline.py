"""Run one child program without network access.

Agent-chosen commands run through here so that nothing they start can reach
another machine or a local service. Linux: this file is the launcher. It
installs a seccomp filter that refuses new sockets, then ``exec``s the real
program; the filter is inherited by every descendant and cannot be removed. It
needs no root and no user namespaces, so it works inside a hardened systemd
unit. macOS: ``sandbox-exec``. Anywhere else there is no isolation, and callers
must refuse to run the command.

shortcut: this closes the network, not the disk. A command can still write any
file the engine's user can; upgrade to a filesystem sandbox when that matters.
"""

from __future__ import annotations

import ctypes
import os
import platform
import struct
import sys

_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_MACOS_PROFILE = "(version 1)(allow default)(deny network*)"

# machine -> (AUDIT_ARCH, syscall numbers to refuse): socket, ptrace,
# process_vm_writev, io_uring_setup, pidfd_getfd. The last four are ways to get
# a socket without calling socket(): through io_uring or from another process.
# socketpair stays allowed because event loops need it and it cannot leave the
# process tree.
_LINUX = {
    "x86_64": (0xC000003E, (41, 101, 311, 425, 438)),
    "aarch64": (0xC00000B7, (198, 117, 271, 425, 438)),
}


def offline_argv(argv: list[str]) -> list[str] | None:
    """Wrap ``argv`` so it runs without network; None when this host cannot."""
    if sys.platform == "darwin" and os.path.exists(_SANDBOX_EXEC):
        return [_SANDBOX_EXEC, "-p", _MACOS_PROFILE, *argv]
    if (
        sys.platform == "linux"
        and platform.machine() in _LINUX
        and sys.maxsize > 2**32
        # A frozen bundle has no python to run this file with.
        and not getattr(sys, "frozen", False)
    ):
        return [sys.executable, "-I", "-S", os.path.abspath(__file__), *argv]
    return None


def _filter(arch: int, refused: tuple[int, ...]) -> bytes:
    """Classic BPF: refuse foreign ABIs and the listed syscalls, allow the rest."""
    ld, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
    allow = 4 + len(refused)
    deny = allow + 1
    ins = [
        (ld, 0, 0, 4),  # seccomp_data.arch
        (jeq, 0, deny - 2, arch),
        (ld, 0, 0, 0),  # seccomp_data.nr
        # x86-64's x32 ABI reuses the arch value with this bit set.
        (jge, deny - 4, 0, 0x40000000),
        # Jump offsets count from the next instruction.
        *((jeq, deny - (5 + i), 0, nr) for i, nr in enumerate(refused)),
        (ret, 0, 0, 0x7FFF0000),  # SECCOMP_RET_ALLOW
        (ret, 0, 0, 0x00050000 | 13),  # SECCOMP_RET_ERRNO, EACCES
    ]
    return b"".join(struct.pack("=HBBI", *i) for i in ins)


def _block_network() -> None:
    class Prog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_char_p)]

    code = _filter(*_LINUX[platform.machine()])
    prog = Prog(len(code) // 8, code)
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    # PR_SET_NO_NEW_PRIVS, then PR_SET_SECCOMP with SECCOMP_MODE_FILTER.
    if prctl(38, 1, 0, 0, 0) or prctl(22, 2, ctypes.addressof(prog), 0, 0):
        raise OSError(ctypes.get_errno(), "cannot block network access")


if __name__ == "__main__":
    try:
        _block_network()
        os.execvp(sys.argv[1], sys.argv[1:])
    except OSError as exc:
        print(f"run_shell: {exc}", file=sys.stderr)
        sys.exit(126)

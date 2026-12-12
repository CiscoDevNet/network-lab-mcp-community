# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Fail-closed isolation for test runs.

A test run lives inside one *isolation root*. The guard refuses, before the
program is executed, any `tmux` invocation whose socket would resolve outside
that root, and it scrubs the environment variables that could select a real
user installation. It is installed in the test process and, through
`isolation_site/sitecustomize.py`, in every Python child process.

This is a safety net against mistakes, not an operating-system sandbox: a
process that deliberately bypasses `subprocess` is not stopped.
"""

from __future__ import annotations

import os
import pwd
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

ROOT_ENV = "NETWORK_LAB_TEST_ISOLATION_ROOT"

# Variables that select (or leak) a real user installation or tmux server.
SCRUBBED = (
    "TMUX", "TMUX_PANE", "NETWORK_LAB_HOME", "PIPX_HOME", "PIPX_BIN_DIR", "PIPX_SHARED_LIBS",
    "PIPX_DEFAULT_PYTHON", "VIRTUAL_ENV", "PYTHONHOME", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
    "NETWORK_LAB_RECORDING_ROOTS", "NETWORK_LAB_RECORDING_STARTUP",
)


class IsolationViolation(RuntimeError):
    """An operation would reach outside the isolation root."""


def real_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def new_root() -> Path:
    # Short path: unix socket paths are limited to about 100 bytes.
    return Path(tempfile.mkdtemp(prefix="nli.", dir="/tmp")).resolve()


def environment(root: Path, base: Optional[dict] = None) -> dict:
    """A clean environment confined to `root` (creates the directories)."""
    root = Path(root).resolve()
    env = {k: v for k, v in (os.environ if base is None else base).items() if k not in SCRUBBED}
    layout = {
        "HOME": "home", "XDG_CONFIG_HOME": "home/.config", "XDG_DATA_HOME": "home/.local/share",
        "XDG_STATE_HOME": "home/.local/state", "XDG_CACHE_HOME": "home/.cache",
        "XDG_RUNTIME_DIR": "run", "TMUX_TMPDIR": "t", "PIPX_HOME": "pipx", "PIPX_BIN_DIR": "bin",
        "TMPDIR": "tmp", "PIP_CACHE_DIR": "home/.cache/pip", "GIT_CONFIG_NOSYSTEM": None,
    }
    for key, rel in layout.items():
        if rel is None:
            env[key] = "1"
            continue
        path = root / rel
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
        env[key] = str(path)
    env["GIT_CONFIG_GLOBAL"] = str(root / "home" / ".gitconfig")
    env[ROOT_ENV] = str(root)
    return env


def _inside(path: str, root: Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(root)
        return True
    except ValueError:
        return False


def _socket_directory(env: dict) -> str:
    base = env.get("TMUX_TMPDIR") or "/tmp"
    return os.path.join(base, f"tmux-{os.getuid()}")


def check_tmux_command(argv: list, env: Optional[dict], root: Path) -> None:
    """Raise IsolationViolation unless this tmux call stays inside `root`."""
    effective = os.environ if env is None else env
    if effective.get("TMUX") or effective.get("TMUX_PANE"):
        raise IsolationViolation("TMUX/TMUX_PANE must not be inherited by a test")
    explicit = None
    named = False
    args = [str(a) for a in argv[1:]]
    index = 0
    while index < len(args) and args[index].startswith("-") and args[index] not in ("-V",):
        flag = args[index]
        if flag == "-S" and index + 1 < len(args):
            explicit = args[index + 1]
            index += 2
            continue
        if flag == "-L" and index + 1 < len(args):
            named = True
            index += 2
            continue
        if flag in ("-f", "-T", "-c") and index + 1 < len(args):
            index += 2
            continue
        index += 1
    if explicit is not None:
        if not _inside(explicit, root):
            raise IsolationViolation(f"tmux -S socket is outside the isolation root: {explicit}")
        return
    directory = _socket_directory(effective)
    if not _inside(directory, root):
        raise IsolationViolation(f"tmux socket directory is outside the isolation root: {directory}")
    del named  # a socket name is fine once its directory is isolated


_installed: Optional[Path] = None
_original_init = None


def install(root: Path) -> None:
    """Install the guard in this process (idempotent)."""
    global _installed, _original_init
    root = Path(root).resolve()
    if _installed == root:
        return
    if _installed is not None:
        raise IsolationViolation("a different isolation root is already installed")
    home = os.environ.get("HOME", "")
    if not home or not _inside(home, root) or Path(os.path.realpath(home)) == real_home():
        raise IsolationViolation("HOME is not inside the isolation root")
    for key in SCRUBBED:
        if os.environ.get(key) and not (key.startswith("PIPX") and _inside(os.environ[key], root)):
            raise IsolationViolation(f"{key} is set in a test environment")
    _original_init = subprocess.Popen.__init__

    def guarded(self, args, *a, **kw):
        argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
        if argv and os.path.basename(os.fsdecode(argv[0])) == "tmux":
            check_tmux_command([os.fsdecode(x) for x in argv], kw.get("env"), root)
        return _original_init(self, args, *a, **kw)

    subprocess.Popen.__init__ = guarded
    _installed = root


def uninstall_for_testing() -> None:
    global _installed, _original_init
    if _original_init is not None:
        subprocess.Popen.__init__ = _original_init
    _installed = None
    _original_init = None


def install_from_environment() -> bool:
    root = os.environ.get(ROOT_ENV)
    if not root:
        return False
    install(Path(root))
    return True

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
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

ROOT_ENV = "NETWORK_LAB_TEST_ISOLATION_ROOT"
# Set only by a plain `pytest` run whose operator deliberately switched on the real-lab tests
# (NETWORK_LAB_REAL_TESTS=1): those tests must be able to start ssh/telnet. The launcher never sets it.
REMOTE_ACCESS_ENV = "NETWORK_LAB_TEST_REMOTE_ACCESS"
# Set by the launcher (never by a test): "PARENT:PREFIX". A tmux socket directory that is a private directory of
# this user, directly inside PARENT and named PREFIX*, is accepted although it is outside the isolation root. It
# exists for a test suite under examination (the original main) that makes its own disposable tmux directory in
# /tmp; the real socket directory (/tmp/tmux-<uid>) never matches.
PRIVATE_TMUX_DIR_ENV = "NETWORK_LAB_TEST_PRIVATE_TMUX_DIR"

# Variables that select (or leak) a real user installation or tmux server.
SCRUBBED = (
    "TMUX", "TMUX_PANE", "NETWORK_LAB_HOME", "PIPX_HOME", "PIPX_BIN_DIR", "PIPX_SHARED_LIBS",
    "PIPX_DEFAULT_PYTHON", "VIRTUAL_ENV", "PYTHONHOME", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
    "NETWORK_LAB_RECORDING_ROOTS", "NETWORK_LAB_RECORDING_STARTUP",
    # Tests that would reach real devices or real tools, and ways of redirecting ssh.
    "NETWORK_LAB_REAL_TESTS", "NETWORK_LAB_STRESS", "NLM_STRESS_SCALE",
    "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "GIT_SSH", "GIT_SSH_COMMAND",
)
# PYTHONPATH is replaced, not merely removed: the launcher sets it to the directory
# that carries the guard into Python children (plus the paths it is told to add).
REPLACED = ("PYTHONPATH",)

# Programs that can reach another machine or use credentials. A test may run one only
# when it is a wrapper that lives inside the isolation root (the SSH test harness
# creates such wrappers, which force an isolated configuration); a system copy is
# never started directly, whatever the path that names it.
REMOTE_ACCESS_PROGRAMS = frozenset({
    "ssh", "sshd", "scp", "sftp", "ssh-agent", "ssh-add", "ssh-keyscan", "ssh-copy-id", "telnet", "ftp",
    "ping", "ping6", "nc", "ncat", "netcat", "traceroute", "mosh", "curl", "wget",
})


class IsolationViolation(RuntimeError):
    """An operation would reach outside the isolation root."""


def stop_tmux_servers_in(root: Path) -> int:
    """End the tmux servers that live in `root`'s own socket directory, so removing the
    root does not strand them. Each session in each socket found there is killed by
    name (a server with no session left exits by itself); only sockets whose path
    resolves inside `root` are ever addressed. Returns the number of sessions killed."""
    root = Path(root).resolve()
    killed = 0
    try:
        sockets = [
            sock for directory in (root / "t").rglob(f"tmux-{os.getuid()}") if directory.is_dir() and not directory.is_symlink()
            for sock in directory.iterdir() if sock.is_socket()
        ]
    except OSError:
        return 0
    for sock in sockets:
        if not _inside(str(sock), root):
            continue
        base = ["tmux", "-S", str(sock)]
        try:
            listing = subprocess.run(base + ["list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            continue
        for name in listing.stdout.split() if listing.returncode == 0 else []:
            try:
                subprocess.run(base + ["kill-session", "-t", name], capture_output=True, timeout=15)
                killed += 1
            except (OSError, subprocess.SubprocessError):
                pass
    return killed


def real_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def new_root() -> Path:
    # Short path: unix socket paths are limited to about 100 bytes.
    return Path(tempfile.mkdtemp(prefix="nli.", dir="/tmp")).resolve()


def environment(root: Path, base: Optional[dict] = None) -> dict:
    """A clean environment confined to `root` (creates the directories)."""
    root = Path(root).resolve()
    env = {k: v for k, v in (os.environ if base is None else base).items() if k not in SCRUBBED and k not in REPLACED}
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


def _is_allowed_private_tmux_dir(path: str) -> bool:
    rule = os.environ.get(PRIVATE_TMUX_DIR_ENV, "")
    if ":" not in rule:
        return False
    parent, _, prefix = rule.partition(":")
    if not prefix or not prefix.replace("-", "").replace("_", "").isalnum():
        return False
    # `path` is the socket directory (`<TMUX_TMPDIR>/tmux-<uid>`) or a -S socket path; examine its private parent.
    real = Path(os.path.realpath(path))
    candidate = real
    while candidate.parent != Path(os.path.realpath(parent)) and candidate.parent != candidate:
        candidate = candidate.parent
    if candidate.parent != Path(os.path.realpath(parent)) or not candidate.name.startswith(prefix):
        return False
    try:
        info = os.lstat(candidate)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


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
        if not _inside(explicit, root) and not _is_allowed_private_tmux_dir(explicit):
            raise IsolationViolation(f"tmux -S socket is outside the isolation root: {explicit}")
        return
    directory = _socket_directory(effective)
    if not _inside(directory, root) and not _is_allowed_private_tmux_dir(directory):
        raise IsolationViolation(f"tmux socket directory is outside the isolation root: {directory}")
    del named  # a socket name is fine once its directory is isolated


def check_remote_access_program(program: str, root: Path) -> None:
    """Raise IsolationViolation when `program` (as named, or as found on PATH) is a
    remote-access tool that does not live inside `root`."""
    name = os.path.basename(program)
    if name not in REMOTE_ACCESS_PROGRAMS or os.environ.get(REMOTE_ACCESS_ENV) == "allowed":
        return
    if os.path.dirname(program):
        resolved = os.path.realpath(program)
    else:
        found = shutil.which(program)
        resolved = os.path.realpath(found) if found else ""
    if not resolved or not _inside(resolved, root):
        raise IsolationViolation(
            f"'{name}' would run from outside the isolation root ({program}); only a wrapper created inside the root may"
        )


_installed: Optional[Path] = None
_original_init = None
_original_exec: dict = {}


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
    remote_allowed = os.environ.get(REMOTE_ACCESS_ENV) == "allowed"
    for key in SCRUBBED:
        if key == "NETWORK_LAB_REAL_TESTS" and remote_allowed:
            continue
        if os.environ.get(key) and not (key.startswith("PIPX") and _inside(os.environ[key], root)):
            raise IsolationViolation(f"{key} is set in a test environment")
    _original_init = subprocess.Popen.__init__

    def guarded(self, args, *a, **kw):
        argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
        if argv and os.path.basename(os.fsdecode(argv[0])) == "tmux":
            check_tmux_command([os.fsdecode(x) for x in argv], kw.get("env"), root)
        if argv and not kw.get("shell"):
            check_remote_access_program(os.fsdecode(argv[0]), root)
        return _original_init(self, args, *a, **kw)

    subprocess.Popen.__init__ = guarded
    for name in ("execv", "execve", "execvp", "execvpe"):
        _original_exec[name] = getattr(os, name)
        setattr(os, name, _guard_exec(name, root))
    for name in ("posix_spawn", "posix_spawnp"):
        if hasattr(os, name):
            _original_exec[name] = getattr(os, name)
            setattr(os, name, _guard_exec(name, root))
    _installed = root


def _guard_exec(name: str, root: Path):
    real = _original_exec[name]

    def guarded(path, *a, **kw):
        check_remote_access_program(os.fsdecode(path), root)
        return real(path, *a, **kw)

    guarded.__name__ = name
    return guarded


def uninstall_for_testing() -> None:
    global _installed, _original_init
    if _original_init is not None:
        subprocess.Popen.__init__ = _original_init
    for name, real in _original_exec.items():
        setattr(os, name, real)
    _original_exec.clear()
    _installed = None
    _original_init = None


def install_from_environment() -> bool:
    root = os.environ.get(ROOT_ENV)
    if not root:
        return False
    install(Path(root))
    return True

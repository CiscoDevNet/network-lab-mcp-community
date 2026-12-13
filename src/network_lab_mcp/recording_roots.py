# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording: where recordings may be saved.

Zero Configuration by Default, Explicit Configuration when Needed:

1. NETWORK_LAB_RECORDING_ROOTS, when it is set at all, is the only source
   (set-but-empty or set-but-invalid is refused, never replaced by a default);
2. otherwise the working directory the MCP server process inherited when it
   started (captured once, when this module is imported, i.e. at process
   start -- the console script does not change directory), if it is safe;
3. otherwise Recording alone is refused (the terminal keeps working).

The default root is fixed for the life of the process. It is never derived
from tool arguments, PWD, HOME, or a later chdir, and it is never silently
re-enabled once it has been invalidated. This module only decides and
describes roots; destination checks and file operations stay in recording.py.
"""

from __future__ import annotations

import errno
import os
import pwd
import tempfile
import weakref

ROOTS_ENV = "NETWORK_LAB_RECORDING_ROOTS"

# Equality only: these shared areas may not be the root itself, but a project
# directory below them is a normal workspace.
_SHARED_TEMP = ("/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp")
_SHARED_AREAS = (
    "/Users", "/home", "/Volumes", "/mnt", "/media", "/opt", "/srv", "/root", "/private", "/var", "/private/var",
    "/Library", "/Applications",
)
# The directory itself and everything below it.
_SYSTEM_AREAS = (
    "/bin", "/sbin", "/usr", "/etc", "/private/etc", "/System", "/dev", "/proc", "/sys", "/boot", "/lib", "/lib64",
    "/Library", "/Applications",
)


def _same(a: str, b: str) -> bool:
    try:
        if os.path.samestat(os.stat(a), os.stat(b)):
            return True
    except OSError:
        pass
    return os.path.realpath(a).casefold() == os.path.realpath(b).casefold()


def _inside_or_equal(child: str, ancestor: str) -> bool:
    child, ancestor = os.path.realpath(child).casefold(), os.path.realpath(ancestor).casefold().rstrip("/")
    return child == ancestor or child.startswith(ancestor + "/")


class _Snapshot(dict):
    """A snapshot dict (a plain dict cannot be weakly referenced, which the
    descriptor's cleanup needs)."""


def capture(path: str | None = None) -> dict:
    """Snapshot of a directory (default: this process's current directory),
    taken once. Failure is recorded, never raised.

    The snapshot keeps the directory open (read-only, close-on-exec, never
    inherited by a program this process starts). Device and inode numbers alone
    do not identify a directory over time: once the directory is deleted and
    nothing refers to it any more, a local file system may give its inode number
    to the next directory created, so a different directory at the same path
    would look like the original. While the descriptor is held the original
    directory object stays allocated and its number cannot be reused, and its
    identity is read from the descriptor, so what was examined is what is
    remembered. The descriptor is closed when the snapshot is discarded and at
    process exit."""
    try:
        raw = path if path is not None else os.getcwd()
        real = os.path.realpath(raw)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(real, flags)
        except OSError as exc:
            if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                return {"ok": False, "reason": "directory_missing"}
            raise
        try:
            info = os.fstat(fd)
        except BaseException:
            os.close(fd)
            raise
        snapshot = _Snapshot(ok=True, path=real, dev=info.st_dev, ino=info.st_ino, fd=fd)
        weakref.finalize(snapshot, os.close, fd)
        return snapshot
    except OSError:
        return {"ok": False, "reason": "cwd_unavailable"}


STARTUP = capture()  # the working directory inherited at process start


def _home_directories() -> list[str] | None:
    """Home directories that may never be a default root: the OS account's
    one and, if different, a valid HOME. None when the OS one is unknown
    (fail closed)."""
    try:
        homes = [pwd.getpwuid(os.getuid()).pw_dir]
    except (KeyError, OSError):
        return None
    env_home = os.environ.get("HOME")
    if env_home and os.path.isabs(env_home) and os.path.isdir(env_home):
        homes.append(env_home)
    return homes


def default_root_problem(real: str, protected: list[str], within=None) -> str | None:
    """Reason a directory cannot be the default root, or None. Protected
    areas are refused only when the directory is one or inside one: a
    directory that merely contains a protected area is allowed (every
    destination is still checked against the protected areas)."""
    if real == "/":
        return "filesystem_root"
    homes = _home_directories()
    if homes is None:
        return "home_directory_unavailable"
    if any(_same(real, home) for home in homes):
        return "home_directory"
    temps = list(_SHARED_TEMP) + [tempfile.gettempdir()]
    if any(_same(real, t) for t in temps if os.path.isdir(t)):
        return "shared_temp"
    if any(_same(real, a) for a in _SHARED_AREAS if os.path.isdir(a)):
        return "shared_area"
    if any(_inside_or_equal(real, a) for a in _SYSTEM_AREAS if os.path.isdir(a)):
        return "system_area"
    within = within or _inside_or_equal
    if any(within(real, p) for p in protected):
        return "protected_path"
    return None


def _result(source, status, reason=None, roots=None) -> dict:
    return {"source": source, "status": status, "reason": reason, "roots": list(roots or [])}


def _explicit(raw: str, protected: list[str], within) -> dict:
    if not raw.strip():
        return _result("explicit_env", "invalid", "empty_explicit_setting")
    roots = []
    for entry in raw.split(os.pathsep):
        if (
            not entry
            or not os.path.isabs(entry)
            or os.path.normpath(entry) not in (entry, entry.rstrip("/"))
            or not os.path.isdir(entry)
        ):
            return _result("explicit_env", "invalid", "invalid_explicit_setting")
        entry = os.path.normpath(entry)
        for prot in protected:
            if within(entry, prot):
                return _result("explicit_env", "invalid", "protected_path")
            if within(prot, entry):
                return _result("explicit_env", "invalid", "protected_ancestor")
        roots.append(entry)
    return _result("explicit_env", "valid", None, roots)


def _startup(snapshot: dict, protected: list[str], within) -> dict:
    if not snapshot.get("ok"):
        return _result("startup_cwd", "unavailable", snapshot.get("reason", "cwd_unavailable"))
    path = snapshot["path"]
    try:
        info = os.stat(path)
        same_place = os.path.realpath(path) == path and os.path.isdir(path)
    except OSError:
        return _result("startup_cwd", "invalidated", "directory_missing")
    expected = (snapshot["dev"], snapshot["ino"])
    if snapshot.get("fd") is not None:
        # The held descriptor is the original directory itself, even after it was deleted or renamed.
        try:
            held = os.fstat(snapshot["fd"])
        except OSError:
            return _result("startup_cwd", "invalidated", "directory_replaced")  # identity cannot be confirmed: fail closed
        expected = (held.st_dev, held.st_ino)
    if not same_place or (info.st_dev, info.st_ino) != expected:
        return _result("startup_cwd", "invalidated", "directory_replaced")
    problem = default_root_problem(path, protected, within)
    if problem:
        return _result("startup_cwd", "unavailable" if problem == "home_directory_unavailable" else "invalid", problem)
    return _result("startup_cwd", "valid", None, [path])


def resolve(protected: list[str], within=None, snapshot: dict | None = None) -> dict:
    """The roots in force for this process, where they come from and why they
    are or are not usable. Read-only: stat calls only, no state of any kind
    is created or changed. An unset variable selects the default; a set one
    (even empty) never does."""
    within = within or _inside_or_equal
    raw = os.environ.get(ROOTS_ENV)
    if raw is not None:
        return _explicit(raw, protected, within)
    return _startup(STARTUP if snapshot is None else snapshot, protected, within)

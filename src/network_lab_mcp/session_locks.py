# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Cross-process serialization of operations on one tmux session.

The tmux server is shared by every Network Lab MCP process that uses the same
socket (the CLI, MCP servers, several source checkouts that share the classic
socket name). A threading lock only serializes threads of one process, so each
session also has an advisory file lock (``flock``):

* Identity: user + the tmux socket (directory and name) + the session name.
  Two processes that address the same session through the same socket always
  contend for the same lock, whatever their execution context, working
  directory or start path. Different sockets (a different TMUX_TMPDIR or a
  different socket name) never share a lock.
* Location: ``<tmux socket base directory>/network-lab-locks-<uid>/``, a
  directory of the same kind as tmux's own ``tmux-<uid>`` (owned by the user,
  mode 0700, never a symlink; anything else is refused). The base directory is
  resolved first, so the operating system's own links (macOS ``/tmp`` ->
  ``/private/tmp``) lead to one identity; every directory on the resolved path
  must belong to root or the user and must not be replaceable by others
  (sticky directories such as ``/tmp`` excepted). The directory is opened
  without following links and, after the lock file is opened, its identity is
  compared with the directory that was examined. It is not inside any
  Network Lab data root, so using a source checkout never creates the default
  package data root, and initialization of one environment never touches
  another's locks.
* Lock files are never deleted by this program (deleting a file that another
  process holds open would let two processes lock two different inodes). If
  something else removes or replaces one between a process opening and locking
  it, the process notices and locks the file that is there now; a removal while
  another process already holds the lock cannot be detected, which is why the
  directory is private and why the lock files are kept. They
  are empty. The operating system releases a lock when its process dies.
* Waiting is bounded; a timeout is reported, never ignored.

This coordinates Network Lab MCP processes with each other. It does not stop
an unrelated program of the same user from running tmux commands directly.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import stat
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

LOCK_DIRECTORY_PREFIX = "network-lab-locks-"
DEFAULT_TIMEOUT = 120.0
_POLL_FIRST = 0.005
_POLL_MAX = 0.05
_MAX_REPLACED = 5


class SessionLockError(OSError):
    """The lock could not be obtained safely (unsafe directory or file, or a timeout)."""


def socket_base_directory(environ: Optional[dict] = None) -> str:
    """The directory tmux resolves its socket directory in (TMUX_TMPDIR, else /tmp)."""
    env = os.environ if environ is None else environ
    return os.path.realpath(env.get("TMUX_TMPDIR") or "/tmp")


def lock_directory(environ: Optional[dict] = None) -> str:
    return os.path.join(socket_base_directory(environ), f"{LOCK_DIRECTORY_PREFIX}{os.getuid()}")


def lock_path(socket_name: str, session_name: str, environ: Optional[dict] = None) -> str:
    """Path of the lock file for one session on one socket (hash-named: no
    caller-supplied text ever becomes a path component)."""
    identity = "\0".join((socket_base_directory(environ), socket_name, session_name)).encode("utf-8")
    return os.path.join(lock_directory(environ), hashlib.sha256(identity).hexdigest()[:40] + ".lock")


@dataclass(frozen=True)
class LockLocation:
    """What is known about the session lock directory, without creating anything.

    ``state`` is one of: ``ok`` (exists and is safe), ``absent`` (does not exist
    yet and may be created: the normal state before the first terminal
    operation), ``unsafe`` (it must not be used) or ``undiagnosable`` (it could
    not be examined). ``detail`` says why."""

    path: str
    base: str
    state: str
    detail: str = ""
    owner_uid: Optional[int] = None
    mode: Optional[int] = None


def _chain_problem(base: str) -> Optional[str]:
    """Why the resolved base directory (and every directory above it) could be
    swapped for something else by another user, or None.

    `base` is already fully resolved, so the operating system's own links (macOS
    /tmp -> /private/tmp, /var -> /private/var) are followed and judged by what
    they lead to. Every directory on the way must belong to root or to this user
    and must not be writable by group or others, except a sticky directory such
    as /tmp, in which nobody else can rename or remove an entry that is not
    theirs."""
    parts = [p for p in base.split(os.sep) if p]
    current = os.sep
    chain = [current]
    for part in parts:
        current = os.path.join(current, part)
        chain.append(current)
    for directory in chain:
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode):
            return f"{directory} is a symbolic link after resolution"
        if not stat.S_ISDIR(info.st_mode):
            return f"{directory} is not a directory"
        if info.st_uid not in (0, os.getuid()):
            return f"{directory} belongs to another user"
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            return f"{directory} can be modified by other users"
    return None


def inspect_lock_location(environ: Optional[dict] = None) -> LockLocation:
    """Examine the lock directory read-only. Acquisition and the doctor share
    this, so they can never disagree about what is safe."""
    base = socket_base_directory(environ)
    directory = lock_directory(environ)
    try:
        problem = _chain_problem(base)
    except FileNotFoundError:
        problem = None
        base_missing = True
    except OSError as exc:
        return LockLocation(directory, base, "undiagnosable", f"cannot examine {base}: {exc.strerror}")
    else:
        base_missing = False
    if problem:
        return LockLocation(directory, base, "unsafe", problem)
    if base_missing:
        return LockLocation(directory, base, "unsafe", f"the tmux socket base directory {base} does not exist")
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        return LockLocation(directory, base, "absent", "not created yet; it is created (mode 0700) on first use")
    except OSError as exc:
        return LockLocation(directory, base, "undiagnosable", f"cannot examine the lock directory: {exc.strerror}")
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return LockLocation(directory, base, "unsafe", "the lock directory is a symbolic link", info.st_uid, mode)
    if not stat.S_ISDIR(info.st_mode):
        return LockLocation(directory, base, "unsafe", "the lock location is not a directory", info.st_uid, mode)
    if info.st_uid != os.getuid():
        return LockLocation(directory, base, "unsafe", "the lock directory is not owned by this user", info.st_uid, mode)
    if mode & 0o077:
        return LockLocation(directory, base, "unsafe", "the lock directory is accessible to other users", info.st_uid, mode)
    return LockLocation(directory, base, "ok", "", info.st_uid, mode)


def _open_lock_directory(environ: Optional[dict] = None) -> int:
    """Open the lock directory for use (creating it when absent) and return a
    descriptor. The checks are made on the opened descriptor, so what was
    checked is what is used."""
    location = inspect_lock_location(environ)
    if location.state in ("unsafe", "undiagnosable"):
        raise SessionLockError(f"the session lock directory {location.path} was not used: {location.detail}")
    if location.state == "absent":
        try:
            os.mkdir(location.path, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise SessionLockError(f"cannot create the session lock directory {location.path}: {exc.strerror}") from exc
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(location.path, flags)
    except OSError as exc:
        raise SessionLockError(f"the session lock directory {location.path} was not used: {exc.strerror}") from exc
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise SessionLockError(
            f"the session lock directory {location.path} is not a private directory owned by this user; it was not used"
        )
    return fd


def _open_lock_file(path: str) -> int:
    directory_fd = _open_lock_directory()
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        # By path, not relative to the descriptor: on macOS an openat() with
        # O_CREAT fails with ENOENT when several processes create the same file
        # at once (observed on first use of a new lock directory). The
        # directory is private and its whole path is judged above; the check
        # below proves that it is still the directory that was examined.
        fd = os.open(path, flags, 0o600)
        examined, named = os.fstat(directory_fd), os.lstat(os.path.dirname(path))
        if (examined.st_dev, examined.st_ino) != (named.st_dev, named.st_ino):
            os.close(fd)
            raise SessionLockError(f"the session lock directory for {path} changed while it was being opened; it was not used")
    except OSError as exc:
        if isinstance(exc, SessionLockError):
            raise
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise SessionLockError(f"the session lock file {path} is a symbolic link; it was not used") from exc
        raise SessionLockError(f"cannot open the session lock file {path}: {exc.strerror}") from exc
    finally:
        os.close(directory_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        os.close(fd)
        raise SessionLockError(f"the session lock file {path} is not a plain file owned by this user; it was not used")
    return fd


def _is_current_lock_file(fd: int, path: str) -> bool:
    """Whether `fd` is still the file that `path` names (it was not unlinked or replaced)."""
    try:
        opened = os.fstat(fd)
        named = os.lstat(path)
    except OSError:
        return False
    return (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino) and opened.st_nlink == 1


class ProcessLock:
    """A lock with the ``threading.Lock`` calling convention (``acquire``,
    ``release``, ``with``) that is exclusive across threads *and* processes."""

    def __init__(self, path: str, description: str, *, timeout: Optional[Callable[[], float]] = None,
                 error: type = SessionLockError) -> None:
        self._path = path
        self._description = description
        self._timeout = timeout or (lambda: DEFAULT_TIMEOUT)
        self._error = error
        self._thread_lock = threading.Lock()
        self._fd: Optional[int] = None

    @property
    def path(self) -> str:
        return self._path

    def locked(self) -> bool:
        return self._thread_lock.locked()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        limit = self._timeout() if timeout is None or timeout < 0 else timeout
        deadline = time.monotonic() + limit
        if not blocking:
            if not self._thread_lock.acquire(False):
                return False
        elif not self._thread_lock.acquire(True, max(limit, 0)):
            raise self._error(self._busy())
        fd: Optional[int] = None
        try:
            fd = _open_lock_file(self._path)
            delay = _POLL_FIRST
            replaced = 0
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                        raise
                else:
                    if _is_current_lock_file(fd, self._path):
                        break
                    # The file was removed or replaced between opening and
                    # locking (for example by a temporary-file cleaner): the
                    # lock just taken guards an inode nobody else will use.
                    # Start over on the file that is there now.
                    replaced += 1
                    if replaced > _MAX_REPLACED:
                        raise SessionLockError(f"the session lock file {self._path} keeps changing; it was not used")
                    stale, fd = fd, None
                    os.close(stale)
                    fd = _open_lock_file(self._path)
                    continue
                if not blocking:
                    os.close(fd)
                    self._thread_lock.release()
                    return False
                if time.monotonic() >= deadline:
                    raise self._error(self._busy())
                time.sleep(delay)
                delay = min(delay * 2, _POLL_MAX)
            self._fd = fd
            return True
        except SessionLockError as exc:
            self._abort(fd)
            raise self._error(str(exc)) from exc
        except BaseException:
            self._abort(fd)
            raise

    def _abort(self, fd: Optional[int]) -> None:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if self._thread_lock.locked() and self._fd is None:
            self._thread_lock.release()

    def _busy(self) -> str:
        return (
            f"{self._description} is in use by another Network Lab MCP operation and did not become free in time. "
            "Nothing was changed; try again."
        )

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        self._thread_lock.release()

    def __enter__(self) -> "ProcessLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()

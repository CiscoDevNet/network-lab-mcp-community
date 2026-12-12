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
  mode 0700, never a symlink; anything else is refused). It is not inside any
  Network Lab data root, so using a source checkout never creates the default
  package data root, and initialization of one environment never touches
  another's locks.
* Lock files are never deleted by this program (deleting a file that another
  process holds open would let two processes lock two different inodes). They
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
from typing import Callable, Optional

LOCK_DIRECTORY_PREFIX = "network-lab-locks-"
DEFAULT_TIMEOUT = 120.0
_POLL_FIRST = 0.005
_POLL_MAX = 0.05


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


def _secure_directory(path: str) -> None:
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise SessionLockError(f"cannot create the session lock directory {path}: {exc.strerror}") from exc
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise SessionLockError(f"the session lock location {path} is not a directory; it was not used")
    if info.st_uid != os.getuid():
        raise SessionLockError(f"the session lock directory {path} is not owned by this user; it was not used")
    if info.st_mode & 0o077:
        raise SessionLockError(f"the session lock directory {path} is accessible to other users; it was not used")


def _open_lock_file(path: str) -> int:
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise SessionLockError(f"the session lock file {path} is a symbolic link; it was not used") from exc
        raise SessionLockError(f"cannot open the session lock file {path}: {exc.strerror}") from exc
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        os.close(fd)
        raise SessionLockError(f"the session lock file {path} is not a plain file owned by this user; it was not used")
    return fd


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
            _secure_directory(os.path.dirname(self._path))
            fd = _open_lock_file(self._path)
            delay = _POLL_FIRST
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                        raise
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

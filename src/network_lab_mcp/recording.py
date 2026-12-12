# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording: save a byte span of an existing terminal log.

Normative design: docs/terminal_recording_design.md. Recording never attaches
a pipe-pane of its own: the source of truth is the per-session log written by
the single existing pipe-pane. Recording failures never block terminal
open/send/read/list/close or session re-creation; Recording itself fails
closed when a boundary, source, destination or result is uncertain.

Lock order (never reversed): in-process Recording lock, Recording flock,
then (briefly) the Terminal I/O session lock."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from network_lab_mcp import execution_context, recording_roots, recording_text, terminal

SCHEMA_VERSION = 1
# Recording state lives in the execution context's state root. Tests may
# replace this with a temporary directory.
_CONTEXT = execution_context.current_context_or_none()
STATE_ROOT = _CONTEXT.recording_state_root if _CONTEXT is not None else None


def _state_root() -> Path:
    if STATE_ROOT is None:
        raise terminal._context_error()
    return STATE_ROOT


ROOTS_ENV = recording_roots.ROOTS_ENV

POLL_INTERVAL = 0.05
STABLE_WINDOW = 0.3
MAX_WAIT = 3.0
LIFECYCLE_LOCK_WAIT = 0.5
MAX_BYTES = 256 * 1024 * 1024
CHUNK = 64 * 1024

_monotonic = time.monotonic
_sleep = time.sleep

STATES = {"RECORDING", "FINALIZING", "COMPLETED", "PARTIAL", "FAILED"}
_RETRYABLE_CODES = {
    "RECORDING_ROOTS_NOT_CONFIGURED",
    "DESTINATION_EXISTS",
    "DESTINATION_PARENT_MISSING",
    "DESTINATION_NOT_ALLOWED",
    "DESTINATION_UNSAFE",
    "WRITE_FAILED",
    "SOURCE_READ_FAILED",
}
_PATH_CHANGE_CODES = {
    "RECORDING_ROOTS_NOT_CONFIGURED",
    "DESTINATION_EXISTS",
    "DESTINATION_PARENT_MISSING",
    "DESTINATION_NOT_ALLOWED",
    "DESTINATION_UNSAFE",
    "WRITE_FAILED",
}
_RESULT_KEYS = (
    "device", "session_name", "recording_id", "state", "path", "format", "started_at", "stop_requested_at",
    "ended_at", "start_offset", "stop_requested_offset", "end_offset", "source_bytes", "saved_bytes", "sha256",
    "synchronization_status", "retryable", "warnings", "error_code", "error_reason", "finalization_reason",
    "session_termination", "allowed_roots", "root_source", "root_status", "root_reason",
)

_AUTH_BLOCK_RE = re.compile(
    r"(?i)(password[^\n]*:|username:|login:|passphrase[^\n]*:|verification code[^\n]*:|"
    r"\(yes/no(/\[fingerprint\])?\)\?|--more--)\s*$"
)


class RecordingError(Exception):
    def __init__(self, code: str, reason: str, retryable: bool = False):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.retryable = retryable


class StateCorrupted(Exception):
    pass


def _fault_point(name: str) -> None:
    """Test hook: crash-injection point (replaced by tests; no-op here)."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# State file
# --------------------------------------------------------------------------


def _paths(device: str) -> tuple[Path, Path]:
    digest = hashlib.sha256(device.encode("utf-8")).hexdigest()[:32]
    root = _state_root()
    return root / f"{digest}.json", root / f"{digest}.lock"


def _valid_source_path(device: str, value) -> bool:
    if not isinstance(value, str):
        return False
    path = Path(value)
    return path.parent == terminal._device_log_dir(device) and bool(terminal._LOG_FILENAME_RE.match(path.name))


def read_state(device: str) -> dict | None:
    """Parsed state, None if there is none. Raises StateCorrupted if it
    exists but cannot be trusted (never treated as IDLE)."""
    if not terminal._NAME_RE.match(device):
        raise StateCorrupted("invalid device id")
    state_path, _ = _paths(device)
    try:
        fd = os.open(str(state_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateCorrupted(f"state file unreadable ({exc.strerror})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4 * 1024 * 1024:
            raise StateCorrupted("state file is not a safe regular file")
        raw = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            raw += chunk
    finally:
        os.close(fd)
    try:
        st = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise StateCorrupted("state file is not valid JSON") from exc
    _validate_state(device, st)
    return st


def _validate_state(device: str, st) -> None:
    if not isinstance(st, dict) or st.get("schema_version") != SCHEMA_VERSION:
        raise StateCorrupted("unsupported or missing schema_version")
    if st.get("device") != device:
        raise StateCorrupted("device mismatch")
    state = st.get("state")
    if state not in STATES:
        raise StateCorrupted("unknown state")
    for key in ("recording_id", "session_identity", "format", "destination_path"):
        if not isinstance(st.get(key), str):
            raise StateCorrupted(f"missing {key}")
    if st["format"] not in ("text", "raw"):
        raise StateCorrupted("bad format")
    if not _valid_source_path(device, st.get("source_log_path")):
        raise StateCorrupted("source log is not a managed log")
    ident = st.get("source_log_identity")
    if not (isinstance(ident, list) and len(ident) == 2 and all(isinstance(i, int) for i in ident)):
        raise StateCorrupted("bad source_log_identity")
    if not isinstance(st.get("tmux_server_identity"), dict):
        raise StateCorrupted("bad tmux_server_identity")
    start = st.get("start_offset")
    if not isinstance(start, int) or start < 0:
        raise StateCorrupted("bad start_offset")
    stop_req, end = st.get("stop_requested_offset"), st.get("end_offset")
    for name, value in (("stop_requested_offset", stop_req), ("end_offset", end)):
        if value is not None and (not isinstance(value, int) or value < start):
            raise StateCorrupted(f"bad {name}")
    if state == "FINALIZING" and stop_req is None:
        raise StateCorrupted("FINALIZING without stop_requested_offset")
    if end is not None and stop_req is not None and end < stop_req:
        raise StateCorrupted("end_offset before stop_requested_offset")
    if state in ("COMPLETED", "PARTIAL") and end is None:
        raise StateCorrupted("finished state without end_offset")
    if state == "FAILED" and not isinstance(st.get("retryable"), bool):
        raise StateCorrupted("FAILED without retryable")


def _persist(device: str, st: dict, tag: str) -> None:
    state_path, _ = _paths(device)
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        os.makedirs(_state_root(), mode=0o700, exist_ok=True)
        data = json.dumps(st, sort_keys=True).encode("utf-8")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, state_path)
        dfd = os.open(str(_state_root()), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise RecordingError("STATE_WRITE_FAILED", f"could not persist the recording state ({exc.strerror})") from exc
    _fault_point(tag)


# --------------------------------------------------------------------------
# Locks
# --------------------------------------------------------------------------

_thread_locks: dict[str, threading.Lock] = {}
_thread_guard = threading.Lock()


def _thread_lock(device: str) -> threading.Lock:
    with _thread_guard:
        return _thread_locks.setdefault(device, threading.Lock())


class RecordingLock:
    """Per-device in-process lock + flock. `timeout` 0 is non-blocking.
    `status` is "ok", "busy" or "error" after acquire()."""

    def __init__(self, device: str, timeout: float):
        self.device = device
        self.timeout = timeout
        self.status = "error"
        self._fd: int | None = None
        self._tl = _thread_lock(device)
        self._have_tl = False

    @property
    def held(self) -> bool:
        return self.status == "ok"

    def acquire(self) -> "RecordingLock":
        deadline = _monotonic() + self.timeout
        if self.timeout > 0:
            got = self._tl.acquire(timeout=self.timeout)
        else:
            got = self._tl.acquire(blocking=False)
        if not got:
            self.status = "busy"
            return self
        self._have_tl = True
        try:
            os.makedirs(_state_root(), mode=0o700, exist_ok=True)
            _, lock_path = _paths(self.device)
            self._fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            while True:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.status = "ok"
                    return self
                except BlockingIOError:
                    if _monotonic() >= deadline:
                        self.status = "busy"
                        break
                    _sleep(0.01)
        except (OSError, terminal.TerminalError):
            self.status = "error"
        self.release()
        return self

    def release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None
        if self._have_tl:
            self._have_tl = False
            self._tl.release()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


# --------------------------------------------------------------------------
# tmux session facts
# --------------------------------------------------------------------------

_OPT_SESSION_ID = "@nlm_session_id"
_OPT_LOG_PATH = "@nlm_log_path"
_OPT_LOG_DEV = "@nlm_log_dev"
_OPT_LOG_INO = "@nlm_log_ino"
_OPT_AUTH = "@nlm_auth"


def _pid_alive(pid) -> bool | None:
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _server_rows() -> tuple[str, list[list[str]] | None]:
    """("ok", rows) when connected, else ("down"|"unknown", None)."""
    try:
        result = terminal._run(
            ["list-sessions", "-F", "#{session_name}\t#{pid}\t#{socket_path}\t#{start_time}"], check=False
        )
    except Exception:  # noqa: BLE001 - tmux missing etc. is "unknown", never "session gone"
        return "unknown", None
    if result.returncode == 0:
        return "ok", [line.split("\t") for line in result.stdout.splitlines() if line.strip()]
    err = result.stderr.lower()
    if "no server running" in err or "error connecting" in err or "no such file" in err:
        return "down", None
    return "unknown", None


def _identity_of(row: list[str]) -> dict:
    return {"pid": int(row[1]) if row[1].isdigit() else None, "socket_path": row[2], "start_time": row[3]}


def classify_session(st: dict) -> tuple[str, str | None]:
    """Section 6 of the design: A..G. Returns (class, finalization_reason)."""
    term = st.get("session_termination")
    if (
        isinstance(term, dict)
        and term.get("confirmed")
        and term.get("session_identity") == st["session_identity"]
        and term.get("tmux_server_identity") == st["tmux_server_identity"]
    ):
        return "G", term.get("reason")
    recorded = st["tmux_server_identity"]
    kind, rows = _server_rows()
    if kind != "ok" or not rows:
        alive = _pid_alive(recorded.get("pid"))
        if alive is False:
            return "B", "tmux_session_lost"
        if kind == "down" and alive is None:
            return "F", None
        return ("D" if (alive or kind == "down") else "F"), None
    if _identity_of(rows[0]) != recorded:
        if _pid_alive(recorded.get("pid")) is False:
            return "B", "tmux_session_lost"
        return "E", None
    names = [row[0] for row in rows]
    if st["session_name"] not in names:
        return "B", "tmux_session_lost"
    try:
        sid = terminal._pane_option(st["session_name"], _OPT_SESSION_ID)
        dead = terminal._pane_state(st["session_name"])
    except terminal.TerminalError:
        return "F", None
    if not sid:
        return "F", None
    if sid != st["session_identity"]:
        return "C", "session_identity_mismatch"
    if dead == "exited":
        return "B", "session_ended"
    if dead != "running":
        return "F", None
    return "A", "explicit_stop"


def _snapshot_session(device: str) -> dict:
    session_name = terminal.derive_production_session_name(device)
    with terminal._session_lock(session_name):
        if not terminal._session_exists(session_name):
            raise RecordingError("SESSION_NOT_AVAILABLE", "no managed terminal session; call terminal_open first")
        sid = terminal._pane_option(session_name, _OPT_SESSION_ID)
        if not sid:
            raise RecordingError(
                "LEGACY_SESSION_UNSUPPORTED",
                "this session was created by an older version without log mapping; close it and open it again",
            )
        try:
            pane_id = terminal._managed_pane_target(session_name)
            logical = terminal._logical_state(session_name)
        except terminal.TerminalError as exc:
            raise RecordingError("SESSION_NOT_AVAILABLE", str(exc)) from exc
        if logical != "running":
            raise RecordingError("SESSION_NOT_AVAILABLE", "the terminal session has ended")
        if terminal._pane_option(session_name, _OPT_AUTH) != sid:
            raise RecordingError("AUTHENTICATION_NOT_CONFIRMED", "authentication of this session was not confirmed")
        try:
            tail = terminal._capture_pane(session_name, 5)
        except terminal.TerminalError as exc:
            raise RecordingError("SESSION_NOT_AVAILABLE", str(exc)) from exc
        last = terminal._last_nonblank_line(tail)
        if not last or _AUTH_BLOCK_RE.search(last):
            raise RecordingError("AUTHENTICATION_NOT_CONFIRMED", "the terminal is not at a usable prompt")
        log_path = terminal._pane_option(session_name, _OPT_LOG_PATH)
        dev, ino = terminal._pane_option(session_name, _OPT_LOG_DEV), terminal._pane_option(session_name, _OPT_LOG_INO)
        if not (log_path and dev.isdigit() and ino.isdigit()) or not _valid_source_path(device, log_path):
            missing = [
                name for name, value in (("log_path", log_path), ("log_dev", dev), ("log_ino", ino)) if not value
            ]
            detail = f"missing {', '.join(missing)}" if missing else "log path or numbers are not valid"
            raise RecordingError("SESSION_IDENTITY_MISMATCH", f"session log mapping is missing or invalid ({detail})")
        kind, rows = _server_rows()
        if kind != "ok" or not rows:
            raise RecordingError("BOUNDARY_UNVERIFIED", "tmux server identity could not be determined")
        return {
            "session_name": session_name,
            "session_identity": sid,
            "pane_identity": pane_id,
            "tmux_server_identity": _identity_of(rows[0]),
            "source_log_path": log_path,
            "source_log_identity": [int(dev), int(ino)],
        }


def _snapshot_still_current(device: str, snap: dict) -> bool:
    session_name = snap["session_name"]
    with terminal._session_lock(session_name):
        try:
            return (
                terminal._session_exists(session_name)
                and terminal._pane_option(session_name, _OPT_SESSION_ID) == snap["session_identity"]
                and terminal._pane_state(session_name) == "running"
            )
        except terminal.TerminalError:
            return False


# --------------------------------------------------------------------------
# Source log access and synchronisation
# --------------------------------------------------------------------------


def _open_source(st: dict) -> int:
    path = st["source_log_path"]
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError as exc:
        raise RecordingError("SOURCE_LOG_MISSING", "the source terminal log no longer exists") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RecordingError("SOURCE_LOG_REPLACED", "the source terminal log was replaced") from exc
        raise RecordingError("SOURCE_READ_FAILED", f"the source log could not be opened ({exc.strerror})", True) from exc
    try:
        info = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise RecordingError("SOURCE_READ_FAILED", "the source log could not be examined", True) from exc
    if not stat.S_ISREG(info.st_mode) or [info.st_dev, info.st_ino] != st["source_log_identity"]:
        os.close(fd)
        raise RecordingError("SOURCE_LOG_REPLACED", "the source terminal log was replaced")
    return fd


def wait_stable(fd: int) -> tuple[str, int | None]:
    """Section 4: poll the log size until unchanged for STABLE_WINDOW,
    bounded by MAX_WAIT. Returns (stable|timeout|unverified, size)."""
    started = _monotonic()
    try:
        last = os.fstat(fd).st_size
    except OSError:
        return "unverified", None
    changed = started
    while True:
        _sleep(POLL_INTERVAL)
        now = _monotonic()
        try:
            size = os.fstat(fd).st_size
        except OSError:
            return "unverified", None
        if size != last:
            last, changed = size, now
        if now - changed >= STABLE_WINDOW:
            return "stable", size
        if now - started >= MAX_WAIT:
            return "timeout", size


# --------------------------------------------------------------------------
# Destination roots and safe publication
# --------------------------------------------------------------------------


def _protected_dirs() -> list[str]:
    from network_lab_mcp import lab

    found = [str(p) for p in (terminal.LOGS_ROOT, STATE_ROOT) if p is not None]
    context = execution_context.current_context_or_none()
    if context is not None:
        found += [str(context.data_root), str(context.state_root)]
        if context.program_root is not None:
            found.append(str(context.program_root))
    with contextlib.suppress(Exception):
        found.append(str(lab.find_lab_root()))
    return found


def _within(child: str, ancestor: str) -> bool:
    child_real, anc_real = os.path.realpath(child), os.path.realpath(ancestor)
    if os.path.normcase(child_real) == os.path.normcase(anc_real):
        return True
    try:
        anc_stat = os.stat(anc_real)
    except OSError:
        anc_stat = None
    cur = child_real
    while True:
        if anc_stat is not None:
            try:
                if os.path.samestat(os.stat(cur), anc_stat):
                    return True
            except OSError:
                pass
        elif os.path.commonpath([cur, anc_real]) == anc_real:
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def root_info() -> dict:
    """The recording roots in force for this process (read-only)."""
    return recording_roots.resolve(_protected_dirs(), _within)


_ROOT_PROBLEM_TEXT = {
    "empty_explicit_setting": f"{ROOTS_ENV} is set but empty; unset it to use the startup working directory",
    "invalid_explicit_setting": f"{ROOTS_ENV} contains an invalid entry",
    "protected_path": "the recording root is, or is inside, a protected Network Lab MCP area",
    "protected_ancestor": f"{ROOTS_ENV} contains a directory that holds a protected Network Lab MCP area",
    "filesystem_root": "the startup working directory is the filesystem root",
    "home_directory": "the startup working directory is a home directory itself; start the client in a project directory",
    "home_directory_unavailable": "the operating system home directory could not be determined",
    "shared_temp": "the startup working directory is a shared temporary directory itself",
    "shared_area": "the startup working directory is a broad shared area itself",
    "system_area": "the startup working directory is inside a system area",
    "cwd_unavailable": "the startup working directory could not be determined",
    "directory_missing": "the startup working directory no longer exists; restart the MCP server from a safe directory",
    "directory_replaced": "the startup working directory was replaced; restart the MCP server from a safe directory",
    "directory_identity_unverified": "the startup working directory could not be verified",
}


def load_roots() -> list[str]:
    info = root_info()
    if info["status"] != "valid":
        reason = info["reason"] or "directory_identity_unverified"
        raise RecordingError(
            "RECORDING_ROOTS_NOT_CONFIGURED", _ROOT_PROBLEM_TEXT.get(reason, "no usable recording root"), True
        )
    return info["roots"]


def _destination_conflicts_with_protected(pfd: int, parent: str, name: str) -> bool:
    """Protected areas, existing or not yet created, may not be written to,
    occupied, or blocked. `pfd` is the already-opened parent (identity is
    read from the descriptor, never from the path); `parent` is its path
    below a root whose components were opened without following symlinks."""
    ids = set()
    fd = os.dup(pfd)
    try:
        for _ in range(4096):
            info = os.fstat(fd)
            ids.add((info.st_dev, info.st_ino))
            up = os.open("..", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0), dir_fd=fd)
            up_info = os.fstat(up)
            os.close(fd)
            fd = up
            if (up_info.st_dev, up_info.st_ino) in ids:
                break
    finally:
        os.close(fd)
    dest_cf = os.path.join(os.path.realpath(parent), name).casefold()
    for prot in _protected_dirs():
        prot_real = os.path.realpath(prot)
        try:
            pst = os.stat(prot_real)
        except OSError:
            pst = None
        if pst is not None and (pst.st_dev, pst.st_ino) in ids:
            return True  # the destination is the protected directory or below it
        prot_cf = prot_real.casefold().rstrip("/")
        if dest_cf == prot_cf or dest_cf.startswith(prot_cf + "/"):
            return True
        if prot_cf.startswith(dest_cf.rstrip("/") + "/"):
            return True  # the file would occupy a protected path or one of its ancestors
        # the parent may be an alias (by identity) of an ancestor of the protected path
        cur = prot_real
        while True:
            up = os.path.dirname(cur)
            if up == cur:
                break
            try:
                ust = os.stat(up)
            except OSError:
                cur = up
                continue
            if (ust.st_dev, ust.st_ino) == (os.fstat(pfd).st_dev, os.fstat(pfd).st_ino):
                if os.path.basename(cur).casefold() == name.casefold():
                    return True
                break
            cur = up
    return False


def _open_parent(dest: str, *, allow_exists: bool = False) -> tuple[int, str, list[int]]:
    """Returns (dir fd, file name, [dev, ino] of the parent). Refuses
    anything unsafe; the fd is the only handle later used to write."""
    if not isinstance(dest, str) or not os.path.isabs(dest) or "\x00" in dest or os.path.normpath(dest) != dest:
        raise RecordingError("DESTINATION_NOT_ALLOWED", "path must be an absolute, normalized path", True)
    parent, name = os.path.split(dest)
    if not name or name in (".", "..") or len(name) > 200:
        raise RecordingError("DESTINATION_NOT_ALLOWED", "path must name a file", True)
    roots = load_roots()
    for root in roots:
        if parent == root or parent.startswith(root.rstrip("/") + "/"):
            break
    else:
        raise RecordingError("DESTINATION_NOT_ALLOWED", "path is outside the allowed recording roots", True)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not (os.supports_dir_fd and os.link in os.supports_dir_fd and os.link in os.supports_follow_symlinks):
        raise RecordingError("DESTINATION_UNSAFE", "this platform lacks the file operations needed for safe publishing")
    try:
        cur = os.open(os.path.realpath(root), flags)
    except OSError as exc:
        raise RecordingError("DESTINATION_UNSAFE", "recording root cannot be opened", True) from exc
    try:
        rel = parent[len(root):].strip("/")
        for comp in [c for c in rel.split("/") if c]:
            try:
                nxt = os.open(comp, flags | nofollow, dir_fd=cur)
            except FileNotFoundError as exc:
                raise RecordingError("DESTINATION_PARENT_MISSING", "parent directory does not exist", True) from exc
            except OSError as exc:
                raise RecordingError("DESTINATION_UNSAFE", "parent path contains a symlink or non-directory", True) from exc
            os.close(cur)
            cur = nxt
        info = os.fstat(cur)
        if _destination_conflicts_with_protected(cur, os.path.join(os.path.realpath(root), rel), name):
            raise RecordingError(
                "DESTINATION_NOT_ALLOWED", "path is inside, or would occupy, a protected Network Lab MCP area", True
            )
        if not allow_exists:
            try:
                os.stat(name, dir_fd=cur, follow_symlinks=False)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise RecordingError("DESTINATION_UNSAFE", "destination cannot be examined", True) from exc
            else:
                raise RecordingError("DESTINATION_EXISTS", "destination already exists", True)
        return cur, name, [info.st_dev, info.st_ino]
    except BaseException:
        os.close(cur)
        raise


def _hash_fd(fd: int) -> tuple[int, str]:
    digest, total = hashlib.sha256(), 0
    while True:
        chunk = os.read(fd, CHUNK)
        if not chunk:
            return total, digest.hexdigest()
        digest.update(chunk)
        total += len(chunk)


def _hash_dest(pfd: int, name: str) -> tuple[list[int], int, str] | None:
    try:
        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=pfd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        size, digest = _hash_fd(fd)
        return [info.st_dev, info.st_ino], size, digest
    finally:
        os.close(fd)


def _unlink_own_tmp(pfd: int, name: str, ident) -> None:
    with contextlib.suppress(OSError):
        info = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        if ident and [info.st_dev, info.st_ino] == list(ident):
            os.unlink(name, dir_fd=pfd)


def _recover_publish(device: str, st: dict) -> str:
    """Resolve a previous attempt's leftovers. Returns "done" when the
    destination is verifiably ours, "fresh" when a new attempt may start;
    raises RECOVERY_REQUIRED when the outcome cannot be established."""
    pub = st.get("publish")
    if not pub:
        return "fresh"
    phase = pub.get("phase")
    try:
        pfd, name, _ = _open_parent(pub["dest"], allow_exists=True)
    except RecordingError as exc:
        if phase in ("ready", "linked", "published"):
            raise RecordingError(
                "RECOVERY_REQUIRED", "the earlier publication could not be re-examined; administrator recovery needed"
            ) from exc
        st["publish"] = None
        return "fresh"
    try:
        tmp_ident = [pub.get("tmp_dev"), pub.get("tmp_ino")]
        if phase == "planned":
            st.setdefault("warnings_save_extra", []).append({"code": "TEMP_FILE_UNVERIFIED", "name": pub.get("tmp_name")})
            st["publish"] = None
            return "fresh"
        if phase == "created":
            _unlink_own_tmp(pfd, pub["tmp_name"], tmp_ident)
            st["publish"] = None
            return "fresh"
        # ready / linked / published
        found = _hash_dest(pfd, name)
        if found is not None:
            ident, size, digest = found
            if ident == tmp_ident and size == pub.get("saved_bytes") and digest == pub.get("sha256"):
                _unlink_own_tmp(pfd, pub["tmp_name"], tmp_ident)
                return "done"
            raise RecordingError(
                "RECOVERY_REQUIRED",
                "a file exists at the destination that this recording cannot prove it published; "
                "administrator recovery needed",
            )
        tmp = _hash_dest(pfd, pub["tmp_name"])
        if tmp and tmp[0] == tmp_ident and tmp[1] == pub.get("saved_bytes") and tmp[2] == pub.get("sha256"):
            try:
                os.link(pub["tmp_name"], name, src_dir_fd=pfd, dst_dir_fd=pfd, follow_symlinks=False)
                os.fsync(pfd)
            except OSError as exc:
                raise RecordingError("RECOVERY_REQUIRED", "republishing the saved temp file failed") from exc
            _unlink_own_tmp(pfd, pub["tmp_name"], tmp_ident)
            return "done"
        st["publish"] = None
        return "fresh"
    finally:
        os.close(pfd)


def _stream_save(device: str, st: dict, dest: str) -> None:
    """Write the fixed span to a temp file, then publish it without
    replacing anything. Updates `st` (publish metadata, saved_bytes,
    sha256, warnings_save) and persists each phase."""
    start, end = st["start_offset"], st["end_offset"]
    raw_len = end - start
    if raw_len > MAX_BYTES:
        raise RecordingError("SIZE_LIMIT_EXCEEDED", "the recorded span exceeds the size limit")
    src = _open_source(st)
    pfd = None
    tmp_name = None
    tfd = None
    try:
        if os.fstat(src).st_size < end:
            raise RecordingError("SOURCE_LOG_TRUNCATED", "the source log is shorter than the recorded span")
        pfd, name, parent_ident = _open_parent(dest)
        attempt = uuid.uuid4().hex[:12]
        tmp_name = f".network-lab-recording-{st['recording_id']}-{attempt}.tmp"
        st["publish"] = {
            "attempt_id": attempt, "dest": dest, "tmp_name": tmp_name, "parent": parent_ident, "phase": "planned",
        }
        _persist(device, st, "tmp_planned")
        try:
            tfd = os.open(
                tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=pfd
            )
        except OSError as exc:
            st["publish"] = None
            raise RecordingError("WRITE_FAILED", f"could not create the temporary file ({exc.strerror})", True) from exc
        tinfo = os.fstat(tfd)
        st["publish"].update(phase="created", tmp_dev=tinfo.st_dev, tmp_ino=tinfo.st_ino)
        _persist(device, st, "tmp_created")

        converter = recording_text.TextConverter() if st["format"] == "text" else None
        digest, written, pos = hashlib.sha256(), 0, start

        def emit(out: bytes) -> None:
            nonlocal written
            if not out:
                return
            written += len(out)
            if written > MAX_BYTES:
                raise RecordingError("SIZE_LIMIT_EXCEEDED", "the saved file would exceed the size limit")
            digest.update(out)
            view = memoryview(out)
            while view:
                n = os.write(tfd, view)
                view = view[n:]

        try:
            while pos < end:
                data = os.pread(src, min(CHUNK, end - pos), pos)
                if not data:
                    raise RecordingError("SOURCE_LOG_TRUNCATED", "the source log ended before the recorded span")
                pos += len(data)
                _fault_point("chunk")
                emit(converter.feed(data) if converter is not None else data)
            if converter is not None:
                emit(converter.feed(b"", True))
            os.fsync(tfd)
        except OSError as exc:
            raise RecordingError("WRITE_FAILED", f"writing the file failed ({exc.strerror})", True) from exc
        warnings = []
        if raw_len == 0:
            warnings.append({"code": "EMPTY_RECORDING"})
        elif converter is not None:
            warnings.extend(converter.warnings())
            if written == 0:
                warnings.append({"code": "TEXT_EMPTY_OUTPUT"})
        st["publish"].update(phase="ready", saved_bytes=written, sha256=digest.hexdigest())
        st["warnings_save"] = warnings + st.pop("warnings_save_extra", [])
        _persist(device, st, "ready")

        # Re-validate right before publishing, then link without replacing.
        pfd2, name2, ident2 = _open_parent(dest)
        os.close(pfd2)
        if ident2 != parent_ident or name2 != name:
            raise RecordingError("DESTINATION_UNSAFE", "the destination directory changed during saving", True)
        try:
            os.link(tmp_name, name, src_dir_fd=pfd, dst_dir_fd=pfd, follow_symlinks=False)
        except FileExistsError as exc:
            raise RecordingError("DESTINATION_EXISTS", "destination already exists", True) from exc
        except OSError as exc:
            raise RecordingError("WRITE_FAILED", f"publishing failed ({exc.strerror})", True) from exc
        st["publish"]["phase"] = "linked"
        _fault_point("linked")
        try:
            os.fsync(pfd)
            linked = os.stat(name, dir_fd=pfd, follow_symlinks=False)
            if [linked.st_dev, linked.st_ino] != [tinfo.st_dev, tinfo.st_ino]:
                raise OSError(errno.EIO, "identity mismatch")
        except OSError as exc:
            raise RecordingError(
                "RECOVERY_REQUIRED", "the published file could not be verified; administrator recovery needed"
            ) from exc
        _unlink_own_tmp(pfd, tmp_name, [tinfo.st_dev, tinfo.st_ino])
        with contextlib.suppress(OSError):
            os.fsync(pfd)
        st["publish"]["phase"] = "published"
    except RecordingError as exc:
        pub = st.get("publish")
        if pub and pub.get("phase") in ("planned", "created", "ready") and pfd is not None and exc.code != "RECOVERY_REQUIRED":
            _unlink_own_tmp(pfd, pub["tmp_name"], [pub.get("tmp_dev"), pub.get("tmp_ino")] if pub.get("tmp_ino") else None)
            st["publish"] = None
        raise
    finally:
        os.close(src)
        if tfd is not None:
            with contextlib.suppress(OSError):
                os.close(tfd)
        if pfd is not None:
            with contextlib.suppress(OSError):
                os.close(pfd)


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------


def _view(device: str, st: dict | None, code: str | None = None, reason: str | None = None) -> dict:
    result = {key: None for key in _RESULT_KEYS}
    result["device"] = device
    info = root_info()
    result.update(
        allowed_roots=info["roots"], root_source=info["source"], root_status=info["status"], root_reason=info["reason"]
    )
    if st is None:
        result["state"] = "IDLE" if code is None or code in ("RECORDING_NOT_STARTED",) else None
        result["error_code"], result["error_reason"] = code, reason
        result["warnings"] = []
        return result
    result.update(
        session_name=st.get("session_name"), recording_id=st.get("recording_id"), state=st["state"],
        path=st.get("destination_path"), format=st.get("format"), started_at=st.get("started_at"),
        stop_requested_at=st.get("stop_requested_at"), ended_at=st.get("ended_at"),
        start_offset=st.get("start_offset"), stop_requested_offset=st.get("stop_requested_offset"),
        end_offset=st.get("end_offset"), source_bytes=st.get("source_bytes"), saved_bytes=st.get("saved_bytes"),
        sha256=st.get("sha256"), synchronization_status=st.get("synchronization_status"),
        retryable=st.get("retryable") if st["state"] == "FAILED" else None,
        warnings=list(st.get("warnings") or []), error_code=st.get("error_code"), error_reason=st.get("error_reason"),
        finalization_reason=st.get("finalization_reason"), session_termination=st.get("session_termination"),
    )
    if code is not None:
        result["error_code"], result["error_reason"] = code, reason
    return result


def _refuse(device: str, st: dict | None, code: str, reason: str) -> dict:
    return _view(device, st, code, reason)


def _corrupt(device: str, exc: Exception) -> dict:
    result = _view(device, None, "STATE_CORRUPTED", f"recording state is unreadable: {exc}; administrator recovery needed")
    result["state"] = None
    return result


def _fail(device: str, st: dict, exc: RecordingError) -> dict:
    retryable = exc.retryable and exc.code in _RETRYABLE_CODES and st.get("end_offset") is not None
    st.update(state="FAILED", retryable=retryable, error_code=exc.code, error_reason=exc.reason)
    try:
        _persist(device, st, "failed")
    except RecordingError as perr:
        return _view(device, st, perr.code, perr.reason)
    return _view(device, st)


# --------------------------------------------------------------------------
# Validation of the tool argument
# --------------------------------------------------------------------------

_ALLOWED = {
    "start": {"action", "path", "format", "acknowledge_failed"},
    "stop": {"action", "path"},
    "status": {"action"},
}


def validate_args(recording) -> dict:
    """Raises ValueError (-> Tool Error) before any state or file change."""
    if not isinstance(recording, dict):
        raise ValueError("recording must be an object")
    action = recording.get("action")
    if action not in _ALLOWED:
        raise ValueError("recording.action must be one of: start, stop, status")
    extra = set(recording) - _ALLOWED[action]
    if extra:
        raise ValueError(f"recording field(s) not allowed for '{action}': {', '.join(sorted(map(str, extra)))}")
    if "path" in recording and (not isinstance(recording["path"], str) or not recording["path"]):
        raise ValueError("recording.path must be a non-empty string")
    if action == "start":
        if "path" not in recording:
            raise ValueError("recording.path is required for start")
        if recording.get("format", "text") not in ("text", "raw"):
            raise ValueError("recording.format must be 'text' or 'raw'")
    if "acknowledge_failed" in recording and not isinstance(recording["acknowledge_failed"], bool):
        raise ValueError("recording.acknowledge_failed must be a boolean")
    return recording


# --------------------------------------------------------------------------
# Control operations
# --------------------------------------------------------------------------


def handle(device: str, recording: dict, *, in_topology: bool) -> dict:
    args = validate_args(recording)
    action = args["action"]
    if not terminal._NAME_RE.match(device):
        raise ValueError("invalid device id")
    if action == "start":
        return _start(device, args)
    if not in_topology:
        try:
            if read_state(device) is None:
                return _refuse(device, None, "DEVICE_NOT_FOUND", "device is not in the active topology and has no recording")
        except StateCorrupted as exc:
            return _corrupt(device, exc)
    if action == "status":
        try:
            st = read_state(device)
        except StateCorrupted as exc:
            return _corrupt(device, exc)
        return _view(device, st)
    return _stop(device, args)


def _lock_or_result(device: str, st_hint: bool = True):
    lock = RecordingLock(device, 0).acquire()
    if lock.status == "ok":
        return lock, None
    if lock.status == "busy":
        try:
            st = read_state(device)
        except StateCorrupted:
            st = None
        return None, _refuse(device, st, "RECORDING_BUSY", "another recording operation is in progress; check status and retry")
    return None, _refuse(device, None, "STATE_WRITE_FAILED", "the recording state directory is not usable")


def _start(device: str, args: dict) -> dict:
    fmt = args.get("format", "text")
    ack = args.get("acknowledge_failed")
    lock, early = _lock_or_result(device)
    if early:
        return early
    with lock:
        try:
            st = read_state(device)
        except StateCorrupted as exc:
            return _corrupt(device, exc)
        previous_failure = None
        if st is not None:
            s = st["state"]
            unrecoverable = s == "FAILED" and st["retryable"] is False
            if s == "FAILED" and st.get("error_code") == "RECOVERY_REQUIRED":
                return _refuse(device, st, "RECOVERY_REQUIRED", "administrator recovery is required before a new recording")
            if ack is not None and not unrecoverable:
                return _refuse(device, st, "ACKNOWLEDGEMENT_NOT_APPLICABLE", "acknowledge_failed applies only to an unrecoverable FAILED recording")
            if s == "RECORDING":
                return _refuse(device, st, "RECORDING_ALREADY_ACTIVE", "a recording is active; run stop first")
            if s == "FINALIZING":
                return _refuse(device, st, "FINALIZATION_PENDING", "an interrupted stop is pending; run stop to recover it")
            if s == "FAILED" and not unrecoverable:
                return _refuse(device, st, "UNRESOLVED_RECORDING", "a failed recording can still be saved; run stop to retry")
            if unrecoverable:
                if ack is not True:
                    return _refuse(device, st, "ACKNOWLEDGEMENT_REQUIRED", "set acknowledge_failed=true to discard the unrecoverable recording")
                previous_failure = {
                    "recording_id": st["recording_id"], "error_code": st.get("error_code"),
                    "error_reason": st.get("error_reason"), "acknowledged_at": _now(),
                }
        elif ack is not None:
            return _refuse(device, None, "ACKNOWLEDGEMENT_NOT_APPLICABLE", "acknowledge_failed applies only to an unrecoverable FAILED recording")
        try:
            pfd, _, _ = _open_parent(args["path"])
            os.close(pfd)
            snap = _snapshot_session(device)
            src_state = dict(snap)
            fd = _open_source(src_state)
            try:
                status, size = wait_stable(fd)
            finally:
                os.close(fd)
            if status == "unverified" or size is None:
                raise RecordingError("BOUNDARY_UNVERIFIED", "the log size could not be observed")
            if not _snapshot_still_current(device, snap):
                raise RecordingError("BOUNDARY_UNVERIFIED", "the session changed while starting")
        except RecordingError as exc:
            return _refuse(device, st, exc.code, exc.reason)
        new = {
            "schema_version": SCHEMA_VERSION, "device": device, "recording_id": uuid.uuid4().hex,
            **snap, "start_offset": size, "stop_requested_offset": None, "end_offset": None,
            "destination_path": args["path"], "format": fmt, "state": "RECORDING", "retryable": None,
            "started_at": _now(), "stop_requested_at": None, "ended_at": None,
            "synchronization_status": {"start": status, "stop": None}, "source_bytes": None, "saved_bytes": None,
            "sha256": None, "warnings": [], "warnings_boundary": [], "error_code": None, "error_reason": None,
            "finalization_reason": None, "intended_final_state": None, "session_termination": None,
            "publish": None,
        }
        if status == "timeout":
            new["warnings_boundary"].append({"code": "LOG_BOUNDARY_NOT_STABLE", "boundary": "start"})
        if previous_failure:
            new["previous_failure"] = previous_failure
        try:
            _persist(device, new, "start_persisted")
        except RecordingError as exc:
            return _refuse(device, st, exc.code, exc.reason)
        new["warnings"] = list(new["warnings_boundary"])
        with contextlib.suppress(RecordingError):
            _persist(device, new, "start_warnings")
        return _view(device, new)


def _destination_policy_refusal(device: str, st: dict, dest) -> dict | None:
    """Refuse, before anything is persisted, a stop whose destination this
    process may not write (outside its roots, protected, or no usable root,
    e.g. the recording was started from another workspace). Nothing about
    the recording changes, so the right workspace can still stop it. Other
    destination problems keep their existing handling."""
    try:
        pfd, _, _ = _open_parent(dest, allow_exists=True)
    except RecordingError as exc:
        if exc.code in ("DESTINATION_NOT_ALLOWED", "RECORDING_ROOTS_NOT_CONFIGURED"):
            return _refuse(device, st, exc.code, exc.reason)
        return None
    os.close(pfd)
    return None


def _stop(device: str, args: dict) -> dict:
    new_path = args.get("path")
    lock, early = _lock_or_result(device)
    if early:
        return early
    with lock:
        try:
            st = read_state(device)
        except StateCorrupted as exc:
            return _corrupt(device, exc)
        if st is None:
            return _refuse(device, None, "RECORDING_NOT_STARTED", "no recording is active")
        s = st["state"]
        if s in ("COMPLETED", "PARTIAL"):
            if new_path is not None:
                return _refuse(device, st, "PATH_CHANGE_NOT_ALLOWED", "the recording is already saved")
            return _view(device, st)
        if s == "FAILED":
            if st.get("error_code") == "RECOVERY_REQUIRED":
                return _view(device, st)
            if not st["retryable"]:
                return _view(device, st)
            if new_path is not None and st.get("error_code") not in _PATH_CHANGE_CODES:
                return _refuse(device, st, "PATH_CHANGE_NOT_ALLOWED", "this failure does not allow a different path")
            refused = _destination_policy_refusal(device, st, new_path or st["destination_path"])
            if refused:
                return refused
            return _finalize(device, st, fresh=False, new_path=new_path)
        if new_path is not None:
            return _refuse(device, st, "PATH_CHANGE_NOT_ALLOWED", "the path can only change when retrying a failed save")
        refused = _destination_policy_refusal(device, st, st["destination_path"])
        if refused:
            return refused
        if s == "FINALIZING":
            return _finalize(device, st, fresh=False)
        return _accept_stop(device, st)


def _accept_stop(device: str, st: dict) -> dict:
    try:
        cls, reason = classify_session(st)
        if cls in ("D", "E", "F"):
            return _refuse(device, st, "BOUNDARY_UNVERIFIED", "the original session's existence could not be determined")
        try:
            fd = _open_source(st)
        except RecordingError as exc:
            return _fail(device, st, exc)
        try:
            if cls != "A":
                status, _ = wait_stable(fd)
                if status != "stable":
                    return _refuse(
                        device, st, "BOUNDARY_UNVERIFIED",
                        "the session appears to have ended but its log is still growing",
                    )
            size = os.fstat(fd).st_size
        except OSError as exc:
            return _fail(device, st, RecordingError("SOURCE_READ_FAILED", f"source log unreadable ({exc.strerror})"))
        finally:
            os.close(fd)
        if size < st["start_offset"]:
            return _fail(device, st, RecordingError("SOURCE_LOG_TRUNCATED", "the source log is shorter than the recording start"))
        intended = "COMPLETED" if cls == "A" else "PARTIAL"
        updated = dict(st)
        updated.update(
            state="FINALIZING", stop_requested_offset=size, stop_requested_at=_now(), end_offset=None,
            intended_final_state=intended, finalization_reason=reason,
        )
        if cls != "A":
            updated["warnings_boundary"] = list(st.get("warnings_boundary", [])) + [{"code": "SESSION_ENDED_BEFORE_STOP"}]
        _persist(device, updated, "stop_accepted")
    except RecordingError as exc:
        return _refuse(device, st, exc.code, exc.reason)
    return _finalize(device, updated, fresh=True)


def _finalize(device: str, st: dict, *, fresh: bool, new_path: str | None = None) -> dict:
    try:
        if st.get("end_offset") is None:
            fd = _open_source(st)
            try:
                if fresh:
                    status, size = wait_stable(fd)
                    sync_warn = []
                    if status == "timeout":
                        sync_warn.append({"code": "LOG_BOUNDARY_NOT_STABLE", "boundary": "stop"})
                    if status == "unverified" or size is None:
                        try:
                            size = os.fstat(fd).st_size
                        except OSError:
                            size = st["stop_requested_offset"]
                        sync_warn.append({"code": "LOG_SYNCHRONIZATION_UNVERIFIED"})
                    if size < st["stop_requested_offset"]:
                        raise RecordingError("SOURCE_LOG_TRUNCATED", "the source log shrank after stop was accepted")
                    st.update(end_offset=size, ended_at=_now())
                    st["synchronization_status"] = {**(st.get("synchronization_status") or {}), "stop": status}
                else:
                    try:
                        size = os.fstat(fd).st_size
                    except OSError as exc:
                        raise RecordingError("SOURCE_READ_FAILED", "source log unreadable") from exc
                    if size < st["stop_requested_offset"]:
                        raise RecordingError("SOURCE_LOG_TRUNCATED", "the recorded range is no longer in the source log")
                    sync_warn = [{"code": "STOP_INTERRUPTED_BEFORE_END_OFFSET"}]
                    st.update(
                        end_offset=st["stop_requested_offset"], ended_at=st["stop_requested_at"],
                        intended_final_state="PARTIAL", finalization_reason="stop_interrupted_before_end_offset",
                    )
                    st["synchronization_status"] = {**(st.get("synchronization_status") or {}), "stop": "unverified"}
            finally:
                os.close(fd)
            st["warnings_boundary"] = list(st.get("warnings_boundary", [])) + sync_warn
            st["source_bytes"] = st["end_offset"] - st["start_offset"]
            st["state"] = "FINALIZING"
            _persist(device, st, "end_offset_persisted")
        st["source_bytes"] = st["end_offset"] - st["start_offset"]
        outcome = _recover_publish(device, st)
        if outcome == "fresh":
            if new_path is not None:
                st["destination_path"] = new_path
            _stream_save(device, st, st["destination_path"])
        else:
            st["saved_bytes"] = st["publish"]["saved_bytes"]
        pub = st["publish"]
        st.update(
            state=st.get("intended_final_state") or "COMPLETED", retryable=None, error_code=None, error_reason=None,
            saved_bytes=pub["saved_bytes"], sha256=pub["sha256"],
        )
        st["warnings"] = list(st.get("warnings_boundary", [])) + list(st.get("warnings_save", []))
        _persist(device, st, "final")
        return _view(device, st)
    except RecordingError as exc:
        if exc.code == "STATE_WRITE_FAILED":
            return _refuse(device, st, exc.code, exc.reason)
        if exc.code == "RECOVERY_REQUIRED":
            exc.retryable = False
        return _fail(device, st, exc)


# --------------------------------------------------------------------------
# Hooks for terminal lifecycle operations and log deletion
# --------------------------------------------------------------------------


def peek_recording_active(device: str) -> bool:
    """Lock-free, never raises: is there a state file in RECORDING?"""
    try:
        st = read_state(device)
    except Exception:  # noqa: BLE001
        return False
    return st is not None and st["state"] == "RECORDING"


@contextlib.contextmanager
def lifecycle_lock(device: str):
    """Best-effort Recording lock for close/re-creation: at most
    LIFECYCLE_LOCK_WAIT, never raises, never blocks the operation."""
    lock = None
    try:
        lock = RecordingLock(device, LIFECYCLE_LOCK_WAIT).acquire()
    except Exception:  # noqa: BLE001
        lock = None
    try:
        yield lock if lock is not None and lock.held else None
    finally:
        if lock is not None:
            lock.release()


def note_termination_intent(device: str, session_name: str, reason: str) -> None:
    """Called with the Recording lock and the session lock held, before the
    close/re-creation. An intent is never evidence of termination."""
    try:
        st = read_state(device)
        if st is None or st["state"] != "RECORDING" or st["session_name"] != session_name:
            return
        if terminal._pane_option(session_name, _OPT_SESSION_ID) != st["session_identity"]:
            return
        kind, rows = _server_rows()
        if kind != "ok" or not rows or _identity_of(rows[0]) != st["tmux_server_identity"]:
            return
        st["session_termination"] = {
            "reason": reason, "session_identity": st["session_identity"],
            "tmux_server_identity": st["tmux_server_identity"], "intent_at": _now(),
            "confirmed": False, "confirmed_at": None,
        }
        _persist(device, st, "termination_intent")
    except Exception:  # noqa: BLE001 - Recording must never block lifecycle operations
        return


def confirm_termination(device: str, session_name: str) -> None:
    """After the close: confirmed only if the old session is verifiably gone."""
    try:
        st = read_state(device)
        term = st.get("session_termination") if st else None
        if not term or term.get("confirmed") or st["state"] != "RECORDING":
            return
        if terminal._session_exists(session_name):
            if terminal._pane_option(session_name, _OPT_SESSION_ID) == st["session_identity"]:
                return
        term["confirmed"], term["confirmed_at"] = True, _now()
        _persist(device, st, "termination_confirmed")
    except Exception:  # noqa: BLE001
        return


@contextlib.contextmanager
def hold_for_deletion(devices):
    """Recording locks for every affected device (sorted, 500 ms each).
    Raises terminal.TerminalError if one cannot be taken (fail closed)."""
    locks = []
    try:
        for device in sorted(set(devices)):
            if not _state_root().is_dir():
                continue
            lock = RecordingLock(device, LIFECYCLE_LOCK_WAIT).acquire()
            locks.append(lock)
            if not lock.held:
                raise terminal.TerminalError(
                    f"Cannot delete logs for '{device}': RECORDING_BUSY (a recording operation holds its lock)."
                )
        yield
    finally:
        for lock in reversed(locks):
            lock.release()


def check_log_deletable(device: str, filenames) -> None:
    """Raises terminal.TerminalError if the device's recording state protects
    one of `filenames`, or if the state cannot be trusted (fail closed)."""
    try:
        st = read_state(device)
    except StateCorrupted as exc:
        raise terminal.TerminalError(
            f"Cannot delete logs for '{device}': recording state is unreadable (STATE_CORRUPTED)."
        ) from exc
    if st is None:
        return
    protected = st["state"] in ("RECORDING", "FINALIZING") or (
        st["state"] == "FAILED" and (st["retryable"] or st.get("error_code") == "RECOVERY_REQUIRED")
    )
    if protected and Path(st["source_log_path"]).name in set(filenames):
        raise terminal.TerminalError(
            f"Cannot delete log '{Path(st['source_log_path']).name}' for '{device}': an unfinished terminal recording needs it."
        )

# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""tmux-based terminal session management for Network Lab MCP.

All terminal state lives in a dedicated tmux server (a separate named socket),
which is the single source of truth for session lifetime. This module does not
keep any session registry of its own.

Two structurally separate session namespaces are used:

    network-lab-device-<device-id>       production topology device sessions
    network-lab-validation-<validation>  local validation-only sessions

The namespaces are distinguished by their fixed prefix, never by searching for
the substring "validation" inside a name. This keeps a legitimate topology
device named e.g. "validation-router" (session
"network-lab-device-validation-router") clearly separate from a validation
session such as "network-lab-validation-terminal-io".

Production and local validation callers share the same internal session
primitives (`_ensure_managed_session`, `_send_literal_text`, `_send_special_keys`,
`_capture_pane`, `_list_sessions`, `_close_session`); only the derived session
name and the launched command differ.
"""

from __future__ import annotations

import contextlib
import enum
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from network_lab_mcp import connection_safety, execution_context, hostkey_tofu, session_locks, ssh_isolation, tunnel_safety

_CONTEXT = execution_context.current_context_or_none()

# The tmux socket of this process's execution context. A Source Checkout keeps
# the socket every checkout has always used; any other context has a socket of
# its own. None only when the context could not be resolved (see _tmux_base()).
TMUX_SOCKET_NAME = _CONTEXT.tmux_socket if _CONTEXT is not None else None

PRODUCTION_PREFIX = "network-lab-device-"
TUNNEL_PREFIX = "network-lab-tunnel-"
DISCOVERY_TUNNEL_PREFIX = "network-lab-discoverytunnel-"
VALIDATION_PREFIX = "network-lab-validation-"
DISCOVERY_PREFIX = "network-lab-discovery-"
BOOTSTRAP_SESSION = "network-lab-bootstrap-initializer"

HISTORY_LIMIT = 20000
DEFAULT_READ_LINES = 100

# Where terminal transcripts are kept: the execution context's state root.
# Tests may replace this with a temporary directory.
LOGS_ROOT = _CONTEXT.terminal_logs_root if _CONTEXT is not None else None


def _context_error() -> "TerminalError":
    error = execution_context.current_context_error()
    return TerminalError(str(error) if error is not None else "The execution context is not available.")


def _logs_root() -> Path:
    if LOGS_ROOT is None:
        raise _context_error()
    return LOGS_ROOT


def _tmux_socket_name() -> str:
    if TMUX_SOCKET_NAME is None:
        raise _context_error()
    return TMUX_SOCKET_NAME

_SESSION_START_FORMAT = "%Y%m%dT%H%M%S"
# Group 1: the session-start timestamp prefix. Group 2 (optional): a
# same-second collision suffix (see _unique_log_path()).
_LOG_FILENAME_RE = re.compile(r"^(\d{8}T\d{6})(?:_(\d+))?\.log$")

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

_SPECIAL_KEYS = {
    "Enter",
    "Escape",
    "Tab",
    "Space",
    "BSpace",
    "Up",
    "Down",
    "Left",
    "Right",
    "Home",
    "End",
    "PageUp",
    "PageDown",
}
_SPECIAL_KEY_RE = re.compile(r"^C-[A-Za-z]$|^M-[A-Za-z]$")


class TerminalError(Exception):
    """A clear, user-facing terminal/session management error."""


# --------------------------------------------------------------------------
# Shared safe SSH password-prompt attribution
#
# OpenSSH's own client-side interactive password prompt is always exactly
# "<user>@<host>'s password: " for whichever hop is currently
# authenticating -- stable, well-documented client-side text (not the
# remote device's own banner/CLI). Matching at this transport level (never
# a device-CLI-specific prompt) is what makes this safely reusable by both
# Discovery's bootstrap login (discovery.py, IOS XR specific elsewhere)
# and normal managed terminal_open() private authentication below (device-
# type agnostic) -- one shared attribution rule, not two independent
# password-prompt parsers.
# --------------------------------------------------------------------------

PASSWORD_PROMPT_RE = re.compile(r"[Pp]assword:\s*$", re.MULTILINE)
SSH_HOP_PASSWORD_PROMPT_RE = re.compile(r"(?P<hop_user>[^\s@]+)@(?P<hop_host>[^\s']+)'s password:\s*$")

# Shared classic-IOS-style login text: originally introduced in
# discovery.py (for Discovery's own IOS XE/IOS Telnet-or-SSH login) and
# moved here once managed terminal_open()'s Telnet authentication (below)
# needed the exact same two patterns -- one definition, not two
# independently-maintained copies. `discovery.py`'s own `_USERNAME_PROMPT_RE`/
# `_IOS_STYLE_PROMPT_RE` now alias these. `IOS_STYLE_PROMPT_RE` matches a
# classic-IOS-style exec prompt in full (just "hostname#"/"hostname>", unlike
# IOS XR's "RP/.../CPU0:hostname#" shape) -- this is the one place a vendor
# prompt shape is recognized outside discovery.py, and only for the narrow,
# already-proven classic-IOS-style Telnet targets this project supports (see
# the Telnet authentication section below), never a generic CLI parser.
USERNAME_PROMPT_RE = re.compile(r"[Uu]sername:\s*$", re.MULTILINE)
IOS_STYLE_PROMPT_RE = re.compile(r"^(?P<hostname>[\w.-]+)[#>]\s*$", re.MULTILINE)
# IOS XR exec prompt, e.g. "RP/0/RP0/CPU0:R1#" (SSOT; discovery aliases it).
IOSXR_PROMPT_RE = re.compile(r"RP/\S+/CPU\d+:(?P<hostname>[^#\s]+)#\s*$", re.MULTILINE)


@dataclass(frozen=True)
class PasswordPromptOutcome:
    """Result of attributing one observed password-prompt line to a
    specific SSH hop. `matched_target` is True only when the prompt can be
    confidently attributed to the target device's own address -- never a
    guess. `reason` is a short, fixed, never-secret description of why a
    prompt was rejected (`matched_target=False`); it never includes any
    access-info content."""

    matched_target: bool
    password: str
    reason: str


def resolve_target_password_prompt(device_config: dict, prompt_line: str) -> PasswordPromptOutcome:
    """Shared safe target-vs-jump-host password-prompt attribution.

    Direct SSH (no `jump_host_config`) is unambiguous: the one password
    prompt that can appear is always the target device's own.

    ProxyJump can show *two* separate password prompts in sequence (one
    per hop), and sending the wrong one to the wrong hop must never
    happen. This reads the prompting hop's own address out of OpenSSH's
    prompt text and only answers when it confidently matches the target
    device's own address; a prompt that matches the jump host's address,
    or that cannot be confidently attributed to either hop, fails closed
    (`matched_target=False`) instead of guessing -- see "Bounded ProxyJump
    limitation" in docs/architecture.md. Callers (discovery.py, and
    _authenticate_managed_session() below) each translate a rejected
    outcome into their own caller-appropriate exception with their own
    wording; this function never raises."""
    jump_host_config = device_config.get("jump_host_config")
    if not jump_host_config:
        return PasswordPromptOutcome(True, device_config.get("password") or "", "")

    hop_match = SSH_HOP_PASSWORD_PROMPT_RE.search(prompt_line) or SSH_KBDINT_PASSWORD_PROMPT_RE.search(prompt_line)
    hop_host = hop_match.group("hop_host") if hop_match else None
    if hop_host is not None and hop_host == str(device_config.get("address")):
        return PasswordPromptOutcome(True, device_config.get("password") or "", "")
    if hop_host is not None and hop_host == str(jump_host_config.get("address")):
        return PasswordPromptOutcome(False, "", "jump-host password prompt")
    return PasswordPromptOutcome(False, "", "ambiguous password prompt")


# --------------------------------------------------------------------------
# Session name derivation
# --------------------------------------------------------------------------


def _validate_identifier(identifier: str, what: str) -> None:
    if not isinstance(identifier, str) or not _NAME_RE.match(identifier):
        raise TerminalError(
            f"{what} '{identifier}' is not a valid identifier. Identifiers must start with "
            "a letter or digit and contain only letters, digits, '-', and '_'."
        )


def derive_production_session_name(device_name: str) -> str:
    """Derive the production tmux session name for an active-topology device."""
    _validate_identifier(device_name, "Device name")
    return f"{PRODUCTION_PREFIX}{device_name}"


def derive_validation_session_name(validation_id: str) -> str:
    """Derive the validation-only tmux session name for a local validation identifier."""
    _validate_identifier(validation_id, "Validation identifier")
    return f"{VALIDATION_PREFIX}{validation_id}"


def derive_discovery_session_name(device_name: str) -> str:
    """Derive the private, temporary Discovery bootstrap tmux session name.

    Structurally separate from both the production and validation
    namespaces (see module docstring) -- never exposed through any public
    MCP tool, and never confused with a topology device's production
    session even when discovering a device outside the active topology."""
    _validate_identifier(device_name, "Device name")
    return f"{DISCOVERY_PREFIX}{device_name}"


def is_production_session(session_name: str) -> bool:
    return session_name.startswith(PRODUCTION_PREFIX)


def derive_tunnel_session_name(device_name: str) -> str:
    """Internal-only SSH tunnel session of a Telnet-via-jump logical session.
    Never addressable by any MCP tool (those derive production names only)."""
    _validate_identifier(device_name, "Device name")
    return f"{TUNNEL_PREFIX}{device_name}"


def derive_discovery_tunnel_session_name(device_name: str) -> str:
    _validate_identifier(device_name, "Device name")
    return f"{DISCOVERY_TUNNEL_PREFIX}{device_name}"


def is_tunnel_session(session_name: str) -> bool:
    return session_name.startswith((TUNNEL_PREFIX, DISCOVERY_TUNNEL_PREFIX))


def is_validation_session(session_name: str) -> bool:
    return session_name.startswith(VALIDATION_PREFIX)


def is_discovery_session(session_name: str) -> bool:
    return session_name.startswith(DISCOVERY_PREFIX)


def production_device_name(session_name: str) -> str:
    """Recover the device name encoded in a production session name."""
    if not is_production_session(session_name):
        raise TerminalError(f"'{session_name}' is not a production session.")
    return session_name[len(PRODUCTION_PREFIX) :]


# --------------------------------------------------------------------------
# Per-session serialization
#
# Different devices execute concurrently; the same device's operations must
# not race each other (tmux send/capture/kill against one pane, and the
# check-then-create in _ensure_managed_session()). One threading.Lock per
# underlying tmux session name (production/validation/Discovery names are
# already namespace-disjoint, so this is naturally one lock per managed
# device *and* transport role) serializes exactly the operations that share
# that one session, while leaving different devices' locks fully
# independent -- never a single global lock around all terminal work (that
# would serialize every device, defeating the point).
#
# Locks are never removed: the set of distinct session names touched over
# one process's lifetime is bounded by the active topology / Discovery
# targets, not by unbounded external input (every session name reaching
# _session_lock() already passed derive_*_session_name()'s
# _validate_identifier()), so a simple process-lifetime registry is
# sufficient. `_registry_guard` protects
# only the dict's own get-or-create step, never the caller's actual
# operation, so acquiring a per-session lock is never itself a point of
# cross-device contention.
# --------------------------------------------------------------------------

_session_locks: dict[str, session_locks.ProcessLock] = {}
_registry_guard = threading.Lock()

# How long an operation waits for another process (or thread) that is working
# on the same session before it gives up with a clear error.
SESSION_LOCK_TIMEOUT = session_locks.DEFAULT_TIMEOUT


def _session_lock(session_name: str) -> "session_locks.ProcessLock":
    """The lock for one session on the current tmux socket: exclusive across
    threads and across Network Lab MCP processes (see session_locks)."""
    path = session_locks.lock_path(_tmux_socket_name(), session_name)
    with _registry_guard:
        lock = _session_locks.get(path)
        if lock is None:
            lock = session_locks.ProcessLock(
                path, f"The terminal session for '{session_name}'", timeout=lambda: SESSION_LOCK_TIMEOUT, error=TerminalError
            )
            _session_locks[path] = lock
        return lock


# --------------------------------------------------------------------------
# Low-level tmux invocation
# --------------------------------------------------------------------------


def _tmux_base() -> list[str]:
    runtime = ssh_isolation.active_runtime()
    if runtime is not None:
        return [runtime.tmux, "-L", _tmux_socket_name()]
    if shutil.which("tmux") is None:
        raise TerminalError("The 'tmux' binary is not available on this system.")
    return ["tmux", "-L", _tmux_socket_name()]


# Commands that never act on an existing session's content or lifecycle, or
# that are used to decide ownership itself; everything else that names one of
# this project's sessions with -t is checked by _guard_session_target().
_UNGUARDED_COMMANDS = frozenset({"new-session", "has-session", "list-sessions", "kill-server", "start-server", "server-info"})
_SESSION_NAME_PREFIX = "network-lab-"
_OWNERSHIP_CACHE_SECONDS = 0.5
_ownership_cache: dict[str, float] = {}
_ownership_cache_lock = threading.Lock()


def _target_session_name(args: list[str]) -> Optional[str]:
    """The Network Lab session an invocation addresses by name, if any."""
    if not args or args[0] in _UNGUARDED_COMMANDS:
        return None
    for index, word in enumerate(args[:-1]):
        if word == "-t":
            name = args[index + 1].lstrip("=").split(":", 1)[0]
            if name.startswith(_SESSION_NAME_PREFIX) and name != BOOTSTRAP_SESSION:
                return name
            return None
    return None


def _guard_session_target(args: list[str]) -> None:
    """Refuse any command that would act on a session of another environment.

    This is the one boundary every tmux call passes through, so no individual
    operation (send, capture, monitor, recording, close, ...) can reach a
    session this context does not own. A session that does not exist is left
    to the command itself to report.
    """
    name = _target_session_name(args)
    if name is None:
        return
    now = time.monotonic()
    with _ownership_cache_lock:
        if _ownership_cache.get(name, 0.0) > now:
            return
    verdict = _session_verdict(name)
    if verdict in ("own", "missing"):
        if verdict == "own":
            with _ownership_cache_lock:
                _ownership_cache[name] = now + _OWNERSHIP_CACHE_SECONDS
        return
    raise _refusal(name, verdict)


def _forget_ownership(session_name: str) -> None:
    with _ownership_cache_lock:
        _ownership_cache.pop(session_name, None)


def _run(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    _guard_session_target(args)
    result = _run_unguarded(args, check=check)
    if args and args[0] == "kill-session":
        name = _target_session_name(["x", *args[1:]]) if "-t" in args else None
        if name:
            _forget_ownership(name)
    return result


def _run_unguarded(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        _tmux_base() + args,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        raise TerminalError(f"tmux command failed: {' '.join(args)}: {result.stderr.strip()}")
    return result


# --------------------------------------------------------------------------
# Internal session-management primitives
#
# These are shared by production terminal_open()/... and the local validation
# helpers below; only the session-name namespace and the launched command
# differ between the two callers.
# --------------------------------------------------------------------------


def _server_has_any_session() -> bool:
    result = _run(["list-sessions", "-F", "#{session_name}"], check=False)
    return result.returncode == 0


# --------------------------------------------------------------------------
# Session ownership
#
# The tmux socket is the isolation boundary between environments: every
# environment other than a Source Checkout has a socket of its own. Checkouts
# still share the one socket they have always used, so every session this code
# creates also carries its execution context's identifier as a tmux user
# option. A session that is tagged for another context is never used, listed
# or closed. A session without a tag was created before ownership tagging
# existed; it is accepted only by a Source Checkout whose own log directory
# proves that this checkout created it (the transcript file that was opened
# when the session started carries the session's start time). Existing
# sessions are never retagged, renamed or closed to resolve an ambiguity.
# --------------------------------------------------------------------------

_OPT_OWNER = "@nlm_context"
# ("|" rather than a tab: tmux rewrites control characters in a non-UTF-8 locale.)
_OWNER_FORMAT = "#{session_created}|#{" + _OPT_OWNER + "}"
_UNTAGGED_LOG_START_TOLERANCE_SECONDS = 3


def _own_context_id() -> str:
    context = execution_context.current_context_or_none()
    if context is None:
        raise _context_error()
    return context.context_id


def _session_device_name(session_name: str) -> Optional[str]:
    for prefix in (PRODUCTION_PREFIX, DISCOVERY_PREFIX, TUNNEL_PREFIX, DISCOVERY_TUNNEL_PREFIX):
        if session_name.startswith(prefix):
            return session_name[len(prefix) :]
    return None


def _untagged_session_is_ours(session_name: str, created_epoch: int) -> bool:
    """True when this Source Checkout's own transcript proves it created the
    session that has no ownership tag."""
    context = execution_context.current_context_or_none()
    if context is None or context.layout != execution_context.LAYOUT_SOURCE_CHECKOUT:
        return False
    device = _session_device_name(session_name)
    if not device or not _NAME_RE.match(device):
        return False
    try:
        names = os.listdir(_logs_root() / device)
    except (OSError, TerminalError):
        return False
    for name in names:
        match = _LOG_FILENAME_RE.match(name)
        if not match:
            continue
        try:
            started = time.mktime(datetime.strptime(match.group(1), _SESSION_START_FORMAT).timetuple())
        except (ValueError, OverflowError):
            continue
        if abs(started - created_epoch) <= _UNTAGGED_LOG_START_TOLERANCE_SECONDS:
            return True
    return False


def _ownership(session_name: str, created: str, tag: str) -> str:
    """own | foreign | unverified."""
    if tag:
        return "own" if tag == _own_context_id() else "foreign"
    try:
        created_epoch = int(created)
    except ValueError:
        return "unverified"
    return "own" if _untagged_session_is_ours(session_name, created_epoch) else "unverified"


def _refusal(session_name: str, verdict: str) -> TerminalError:
    if verdict == "foreign":
        why = "belongs to another Network Lab environment"
    else:
        why = "has no ownership record that proves it belongs to this environment"
    return TerminalError(
        f"A tmux session named '{session_name}' exists but {why}, so it was not used. It was not changed or closed; "
        "close it from the environment that created it (or from tmux directly), then try again."
    )


def tag_session_owner(session_name: str) -> None:
    """Record this context as the owner of a session this process created."""
    _run_unguarded(["set-option", "-t", session_name, _OPT_OWNER, _own_context_id()])
    _forget_ownership(session_name)


def _session_identity(session_name: str) -> tuple[str, Optional[str]]:
    """(own | foreign | unverified | missing, tmux session id) for the named
    session. The session id (``$N``) is unique for the life of the tmux server:
    a session that is killed and recreated under the same name gets a new id."""
    if _run_unguarded(["has-session", "-t", session_name], check=False).returncode != 0:
        return "missing", None
    # (display-message alone cannot tell a missing session apart: tmux answers
    # an unknown target with an empty success.)
    result = _run_unguarded(["display-message", "-p", "-t", session_name, "#{session_id}|" + _OWNER_FORMAT], check=False)
    if result.returncode != 0:
        return "missing", None
    session_id, _, rest = result.stdout.rstrip("\n").partition("|")
    created, _, tag = rest.partition("|")
    if not session_id.startswith("$"):
        return "missing", None
    return _ownership(session_name, created, tag), session_id


def _session_verdict(session_name: str) -> str:
    """own | foreign | unverified | missing for the named session."""
    return _session_identity(session_name)[0]


def _verified_session_id(session_name: str) -> Optional[str]:
    """The id of the session `session_name` if it exists and is owned by this
    context; None if it does not exist; TerminalError if it belongs to someone
    else. Operations that act on the session address it by this id, so a session
    that was replaced after the check is never the one acted on (the id of the
    verified session no longer exists and the command fails)."""
    if session_name == BOOTSTRAP_SESSION or not session_name.startswith(_SESSION_NAME_PREFIX):
        return session_name if _run_unguarded(["has-session", "-t", session_name], check=False).returncode == 0 else None
    verdict, session_id = _session_identity(session_name)
    if verdict == "missing":
        return None
    if verdict != "own" or session_id is None:
        raise _refusal(session_name, verdict)
    return session_id


def _session_exists(session_name: str) -> bool:
    """Whether the session exists. A session owned by another environment (or
    one whose ownership cannot be confirmed) is refused with TerminalError
    rather than reported as usable."""
    if session_name == BOOTSTRAP_SESSION or not session_name.startswith(_SESSION_NAME_PREFIX):
        # The internal keep-alive session and names outside this project's
        # namespace are not subject to ownership.
        return _run_unguarded(["has-session", "-t", session_name], check=False).returncode == 0
    verdict = _session_verdict(session_name)
    if verdict == "missing":
        return False
    if verdict != "own":
        raise _refusal(session_name, verdict)
    return True


def _create_session(session_name: str, command: list[str]) -> None:
    _run(["new-session", "-d", "-s", session_name, "-x", "220", "-y", "50", *command])
    try:
        tag_session_owner(session_name)
    except BaseException:
        _run_unguarded(["kill-session", "-t", session_name], check=False)  # our own half-built session
        raise


# Fixed, non-interactive launch wrapper for managed (production and
# Discovery) sessions. The transport (ssh/telnet) is started with `exec`, so
# it *replaces* this shell as the pane's main process: when the transport
# ends, the pane has no process left and tmux keeps it as a dead pane
# (remain-on-exit) -- there is no local shell for later input to reach.
#
# The `read` is a start gate. It keeps the pane blocked until the caller has
# finished configuring it (remain-on-exit, logging, identity), so a transport
# that fails immediately can neither die unlogged nor die before
# remain-on-exit applies. Every way of leaving this script other than a
# successful `exec` is an `exit` with a non-zero status (missing command,
# gate EOF, SIGHUP, exec failure); none leaves an interactive shell. The
# command to run is passed as separate argv words (never re-parsed by a
# shell), and carries no secrets.
_LAUNCH_GATE_SCRIPT = (
    '[ "$#" -ge 1 ] || exit 2; '
    "IFS= read -r _nlm_gate || exit 1; "
    'exec "$@"; '
    "exit 127"
)

# tmux user options recording the identity of a managed session's one pane.
# Window-scoped so they resolve from the pane itself.
_OPT_PANE_ID = "@nlm_pane_id"
_OPT_PANE_PID = "@nlm_pane_pid"
_OPT_GATE = "@nlm_gate"
_GATE_OPEN = "open"
_GATE_PENDING = "pending"


def _release_launch_gate(pane_id: str) -> None:
    """Internal only: lets the launch wrapper proceed to `exec` the transport.
    Never reachable from terminal_send(): that path refuses a pane whose
    gate is not open."""
    _run(["send-keys", "-t", pane_id, "--", "Enter"])


# Terminal Recording support (docs/terminal_recording_design.md): the pane
# records which creation unit it is, which log file it pipes to, and (later)
# that authentication succeeded. No secrets are stored in these options.
_OPT_SESSION_ID = "@nlm_session_id"
_OPT_LOG_PATH = "@nlm_log_path"
_OPT_LOG_DEV = "@nlm_log_dev"
_OPT_LOG_INO = "@nlm_log_ino"
_OPT_AUTH = "@nlm_auth"

_AUTH_PROMPT_RE = re.compile(
    r"(?i)(password[^\n]*:|username:|login:|passphrase[^\n]*:|verification code[^\n]*:|"
    r"\(yes/no(/\[fingerprint\])?\)\?|--more--)\s*$"
)


def _record_session_log_mapping(pane_id: str, log_path: Path) -> None:
    info = os.stat(log_path)
    _run(["set-option", "-w", "-t", pane_id, _OPT_SESSION_ID, uuid.uuid4().hex])
    _run(["set-option", "-w", "-t", pane_id, _OPT_LOG_PATH, str(log_path)])
    _run(["set-option", "-w", "-t", pane_id, _OPT_LOG_DEV, str(info.st_dev)])
    _run(["set-option", "-w", "-t", pane_id, _OPT_LOG_INO, str(info.st_ino)])


def _mark_authenticated(session_name: str) -> None:
    """Record, for this creation unit only, that the managed open flow
    finished authentication without error and the pane is alive at a
    non-authentication prompt. Best effort: never raises, never changes
    what the open call returns."""
    try:
        session_id = _pane_option(session_name, _OPT_SESSION_ID)
        if not session_id or _pane_state(session_name) != "running":
            return
        last = _last_nonblank_line(_capture_pane(session_name, 5))
        if last and not _AUTH_PROMPT_RE.search(last):
            _run(["set-option", "-w", "-t", session_name, _OPT_AUTH, session_id], check=False)
    except Exception:  # noqa: BLE001
        logging.getLogger("network_lab_mcp").info("authentication marker not recorded")


def _create_logged_session(session_name: str, device_name: str, command: list[str]) -> None:
    """Create a managed session whose pane runs the transport directly.

    Order matters and is deliberate:
      1. remain-on-exit is already on server-wide (_ensure_tmux_environment)
         and is set again on the new window before anything can exit;
      2. the pane starts blocked on the launch gate, running no transport;
      3. its identity is recorded and persistent pipe-pane logging is
         attached and verified -- so the very first output (banner, host-key
         text, the first password prompt, or an immediate failure message)
         is logged;
      4. only then is the gate released and the transport `exec`ed.
    Any failure before the gate opens removes the half-built session."""
    if not command or not all(isinstance(word, str) and word for word in command):
        raise TerminalError("Invalid transport command.")
    result = _run(
        [
            "new-session", "-d", "-s", session_name, "-x", "220", "-y", "50",
            "-P", "-F", "#{pane_id} #{pane_pid}",
            "/bin/sh", "-c", _LAUNCH_GATE_SCRIPT, "sh", *command,
        ]
    )
    try:
        tag_session_owner(session_name)
        fields = result.stdout.split()
        if len(fields) != 2 or not fields[0].startswith("%"):
            raise TerminalError("Could not determine the new session's pane identity.")
        pane_id, pane_pid = fields
        _run(["set-option", "-w", "-t", pane_id, "remain-on-exit", "on"])
        if _run(["show-options", "-w", "-v", "-t", pane_id, "remain-on-exit"]).stdout.strip() != "on":
            raise TerminalError("remain-on-exit could not be enabled for the new session.")
        _run(["set-option", "-w", "-t", pane_id, _OPT_PANE_ID, pane_id])
        _run(["set-option", "-w", "-t", pane_id, _OPT_PANE_PID, pane_pid])
        _run(["set-option", "-w", "-t", pane_id, _OPT_GATE, _GATE_PENDING])
        log_path = _start_session_logging(session_name, device_name)
        try:
            _record_session_log_mapping(pane_id, log_path)
        except Exception:  # noqa: BLE001 - Recording support must never prevent a session from opening
            logging.getLogger("network_lab_mcp").warning("terminal recording log mapping could not be recorded")
        if _run(["display-message", "-p", "-t", pane_id, "#{pane_pipe}"]).stdout.strip() != "1":
            raise TerminalError("Terminal logging could not be enabled for the new session.")
        _release_launch_gate(pane_id)
        _run(["set-option", "-w", "-t", pane_id, _OPT_GATE, _GATE_OPEN])
    except BaseException:
        _run_unguarded(["kill-session", "-t", session_name], check=False)  # our own half-built session
        _forget_ownership(session_name)
        raise


def _pane_exit_description(session_name: str) -> str:
    result = _run(
        ["list-panes", "-t", session_name, "-F", "#{pane_dead_status}|#{pane_dead_signal}"], check=False
    )
    status, _, signal = (result.stdout.strip().splitlines() or ["|"])[0].partition("|")
    if signal:
        return f"signal {signal}"
    return f"exit status {status}" if status else "exit status unknown"


def _managed_pane_target(session_name: str) -> str:
    """Verify, fail-closed, that `session_name` is a managed session whose
    single pane is the one recorded at creation, is alive, and has been
    released from its start gate; return that pane's id for use as the tmux
    target (so a later session of the same name can never be addressed by
    mistake). Raises TerminalError with a stable reason otherwise."""
    result = _run(
        [
            "list-panes", "-t", session_name, "-F",
            f"#{{pane_id}}\t#{{pane_dead}}\t#{{{_OPT_PANE_ID}}}\t#{{{_OPT_GATE}}}",
        ],
        check=False,
    )
    if result.returncode != 0:
        if not _session_exists(session_name):
            raise TerminalError(f"Session '{session_name}' does not exist.")
        raise TerminalError(f"Session '{session_name}': session state unavailable.")
    rows = [line.split("\t") for line in result.stdout.splitlines() if line.strip()]
    if len(rows) != 1 or len(rows[0]) != 4:
        raise TerminalError(f"Session '{session_name}': session identity mismatch (unexpected pane layout).")
    pane_id, dead, recorded_id, gate = rows[0]
    if not recorded_id:
        raise TerminalError(
            f"Session '{session_name}': session identity could not be verified (it was not created by this "
            "version). Close it with terminal_close() and open it again."
        )
    if recorded_id != pane_id:
        raise TerminalError(f"Session '{session_name}': session identity mismatch.")
    if dead == "1":
        raise TerminalError(
            f"Session '{session_name}': session exited ({_pane_exit_description(session_name)}). "
            "Use terminal_read() for the final output, then terminal_close() or terminal_open() to reconnect."
        )
    if gate != _GATE_OPEN:
        raise TerminalError(f"Session '{session_name}': session is not ready yet.")
    return pane_id


def _send_target(session_name: str) -> str:
    """tmux target for sending input to `session_name`: managed namespaces
    (production and Discovery) go through the identity/liveness guard;
    local validation sessions keep their plain session target."""
    if is_production_session(session_name) or is_discovery_session(session_name) or is_tunnel_session(session_name):
        return _managed_pane_target(session_name)
    if not _session_exists(session_name):
        raise TerminalError(f"Session '{session_name}' does not exist.")
    return session_name


def _kill_session_if_exists(session_name: str) -> None:
    if _session_exists(session_name):
        _run(["kill-session", "-t", session_name], check=False)


def _ensure_tmux_environment() -> bool:
    """Ensure the dedicated tmux server exists and the history-limit is configured.

    Returns True if a temporary bootstrap session had to be created to start
    the dedicated tmux server. The bootstrap session is internal only and is
    never exposed through any public tool.

    The "does any session exist yet" check below is the one place a
    different-device race can still reach across two distinct per-device
    locks: two different devices' first-ever opens can both see
    an empty server and both try to create the *same* shared bootstrap
    session name. Rather than adding a second, separate global lock just
    for this rare one-time window, tolerate the race directly -- a losing
    caller's own create fails, but by then the server unquestionably has a
    session (the winner's), so it simply proceeds.
    """
    bootstrap_created = False
    if not _server_has_any_session():
        try:
            _create_session(BOOTSTRAP_SESSION, ["cat"])
            bootstrap_created = True
        except TerminalError:
            if not _server_has_any_session():
                raise
    # Idempotent: safe to run on every call, including when the server and its
    # managed panes already existed before this process started.
    _run(["set-option", "-g", "history-limit", str(HISTORY_LIMIT)])
    # Keep a pane around after its command exits (e.g. ssh/telnet disconnects)
    # so terminal_read() can still observe the final output instead of the
    # session silently disappearing.
    _run(["set-option", "-g", "remain-on-exit", "on"])
    return bootstrap_created


def _ensure_managed_session(session_name: str, command: list[str], *, log_device_name: str | None = None) -> bool:
    """Ensure a managed session exists, creating it with `command` if needed.

    Returns True if an existing session was reused, False if a new one was
    created. Existing sessions are never destroyed to reapply configuration.

    `log_device_name`, when given, creates the session via
    _create_logged_session() instead of _create_session() -- logging
    attached before `command` starts, rather than after. Reuse never
    touches logging either way (a reused session is already logging from
    when it was first created)."""
    bootstrap_created = _ensure_tmux_environment()
    reused = _session_exists(session_name)
    if not reused:
        if log_device_name is not None:
            _create_logged_session(session_name, log_device_name, command)
        else:
            _create_session(session_name, command)
    if bootstrap_created and session_name != BOOTSTRAP_SESSION:
        _kill_session_if_exists(BOOTSTRAP_SESSION)
    return reused


# Bounded waits for the three buffer-transport tmux client calls. Each is a
# local Unix-socket round trip that normally completes in milliseconds; the
# bounds only stop a wedged tmux server from blocking a worker (and the
# per-session lock it holds) forever. They sit well under the Managed login
# (15s) and Discovery per-command timeouts. A timeout is never retried.
_BUFFER_LOAD_TIMEOUT_SECONDS = 10
_BUFFER_PASTE_TIMEOUT_SECONDS = 10
_BUFFER_CLEANUP_TIMEOUT_SECONDS = 5

# Outcomes of _cleanup_buffer(). Reporting only: no outcome ever triggers a
# further (possibly dangerous) buffer command.
BUFFER_CLEANED = "CLEANED"
BUFFER_ALREADY_ABSENT = "ALREADY_ABSENT"
BUFFER_CLEANUP_FAILED = "CLEANUP_FAILED"

_log = logging.getLogger(__name__)


def _new_buffer_name() -> str:
    """A buffer name unique to ONE send operation, across threads and
    processes. It never contains the payload, session, device or user."""
    return f"nlm-{os.getpid()}-{uuid.uuid4().hex}"


def _tmux_exec(args: list[str], *, stdin: bytes | None, timeout: float) -> tuple[str, int, str]:
    """Run one tmux client call with a finite timeout. Returns (status,
    returncode, stderr) with status "ok", "timeout" or "oserror". Every
    external exception is reduced to a status here, so no exception object
    (which may carry stdin/stdout/stderr) outlives this function. stderr is
    for local classification only and is never copied into an error."""
    _guard_session_target(args)
    argv = _tmux_base() + args
    status = "ok"
    result = None
    try:
        result = subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        status = "timeout"
    except (OSError, subprocess.SubprocessError):
        status = "oserror"
    if result is None:
        return status, -1, ""
    err = result.stderr or b""
    if isinstance(err, bytes):
        err = err.decode("utf-8", errors="replace")
    return status, result.returncode, err


def _cleanup_buffer(buffer_name: str) -> str:
    """Remove this operation's own buffer after a failed send, safely.

    `delete-buffer -b NAME` alone is forbidden: tmux 3.2a/3.3a fall back to
    the NEWEST buffer when NAME does not exist and delete that (another
    operation's) buffer. `save-buffer -b NAME /dev/null ; delete-buffer -b
    NAME` is one client call: save-buffer fails for a missing NAME (no
    fallback) and tmux then skips the rest of the command list, so
    delete-buffer only runs for a buffer that existed an instant earlier.
    The content goes to /dev/null, never to this process. This is not
    atomic; safety rests on buffer ownership (the name is unique to this
    operation and only this operation touches it) -- see
    docs/architecture.md."""
    status, rc, err = _tmux_exec(
        ["save-buffer", "-b", buffer_name, "/dev/null", ";", "delete-buffer", "-b", buffer_name],
        stdin=None,
        timeout=_BUFFER_CLEANUP_TIMEOUT_SECONDS,
    )
    if status == "ok" and rc == 0:
        return BUFFER_CLEANED
    if status == "ok" and err.strip() == f"no buffer {buffer_name}":
        return BUFFER_ALREADY_ABSENT
    _log.warning("tmux buffer cleanup failed; a residual buffer may remain")
    return BUFFER_CLEANUP_FAILED


def _send_text_via_stdin(session_name: str, text: str, *, pinned_pane: str | None = None) -> None:
    """Deliver `text` into `session_name`'s pane without ever placing it in
    a subprocess's own argv: `text` is piped (explicit UTF-8 bytes) to
    `tmux load-buffer -` into a buffer unique to this one operation, then
    `tmux paste-buffer -r -d` types it into the pane; `-d` deletes the
    buffer, so success runs NO further delete (a second delete-buffer of an
    already-deleted name made tmux 3.2a delete another worker's newest
    buffer). `-r` is required: the default replaces LF with CR.

    Failure paths clean up only this operation's own buffer via
    _cleanup_buffer(). Errors are fixed messages; no external stderr,
    exception object or payload is ever copied or chained into them, and
    nothing is retried: after a paste timeout delivery is unknown.

    `pinned_pane`, when given, is the exact pane id (recorded earlier, with
    its ownership verified) to type into: the text is then never routed by
    session name, so a recreated or vanished pane can only make the send
    fail, never land in a different pane."""
    target = pinned_pane if pinned_pane is not None else _send_target(session_name)

    encoding_failed = False
    payload = b""
    try:
        payload = text.encode("utf-8")
    except UnicodeEncodeError:
        encoding_failed = True
    if encoding_failed:
        raise TerminalError("Input cannot be encoded as UTF-8")

    buffer_name = _new_buffer_name()

    status, rc, _err = _tmux_exec(
        ["load-buffer", "-b", buffer_name, "-"], stdin=payload, timeout=_BUFFER_LOAD_TIMEOUT_SECONDS
    )
    if status == "timeout" or status == "oserror" or rc != 0:
        message = "tmux load-buffer timed out" if status == "timeout" else "tmux load-buffer failed"
        if status != "oserror":
            _cleanup_buffer(buffer_name)  # buffer state unknown (may exist)
        raise TerminalError(message)

    status, rc, err = _tmux_exec(
        ["paste-buffer", "-r", "-d", "-b", buffer_name, "-t", target],
        stdin=None,
        timeout=_BUFFER_PASTE_TIMEOUT_SECONDS,
    )
    if status == "ok" and rc == 0:
        return
    if status == "ok" and err.strip() == f"no buffer {buffer_name}":
        # Our buffer is already gone: nothing to clean, and cleaning would
        # only risk tmux's newest-buffer fallback on older versions.
        raise TerminalError("tmux buffer unexpectedly disappeared")
    if status == "timeout":
        message = "tmux paste-buffer timed out; delivery result is unknown"
    elif status == "ok" and err.strip().startswith("can't find"):
        message = "tmux target pane is unavailable"
    else:
        message = "tmux paste-buffer failed"
    _cleanup_buffer(buffer_name)
    raise TerminalError(message)


def _send_literal_text(session_name: str, text: str) -> None:
    """Ordinary operator/terminal_send() text -- see _send_text_via_stdin().
    `text` may itself be a username, password or other private value, so
    this path gets the same argv/error-message safety as credential input."""
    _send_text_via_stdin(session_name, text)


def _send_secret_text(session_name: str, secret: str) -> None:
    """Dedicated credential input (a password, or a Telnet username): see
    _send_text_via_stdin(). Kept as its own named wrapper so every
    credential call site reads unambiguously as credential-handling code."""
    _send_text_via_stdin(session_name, secret)


def _send_special_keys(session_name: str, keys: list[str]) -> None:
    target = _send_target(session_name)
    for key in keys:
        if key not in _SPECIAL_KEYS and not _SPECIAL_KEY_RE.match(key):
            raise TerminalError(
                f"Unsupported special key '{key}'. Supported: {sorted(_SPECIAL_KEYS)} "
                "or 'C-<letter>' / 'M-<letter>' combinations."
            )
    if keys:
        _run(["send-keys", "-t", target, "--", *keys])


def _send_enter(session_name: str, *, pinned_pane: str | None = None) -> None:
    target = pinned_pane if pinned_pane is not None else _send_target(session_name)
    _run(["send-keys", "-t", target, "--", "Enter"])


def _capture_pane(session_name: str, lines: int) -> str:
    session_id = _verified_session_id(session_name)
    if session_id is None:
        raise TerminalError(f"Session '{session_name}' does not exist.")
    # Capture the whole available buffer (history + current screen) and slice
    # in Python. tmux's negative -S offsets are relative to history, which is
    # empty until the visible pane has scrolled at least once, so asking tmux
    # itself for "the last N lines" via -S/-E is unreliable while a pane is
    # still filling its first screen. capture-pane is cheap even over the
    # full history, so this stays simple and correct in both cases.
    result = _run(["capture-pane", "-t", session_id, "-p", "-S", "-"])
    text = result.stdout.rstrip("\n")
    if not text:
        return ""
    return "\n".join(text.split("\n")[-lines:])


def _pane_state(session_name: str) -> str:
    result = _run(["list-panes", "-t", session_name, "-F", "#{pane_dead}"], check=False)
    if result.returncode != 0:
        return "unknown"
    lines = result.stdout.strip().splitlines()
    return "exited" if lines and lines[0] == "1" else "running"


def _list_owned_sessions(prefixes: tuple[str, ...]) -> list[str]:
    """Names of the sessions of this environment that start with one of
    `prefixes`, from ONE tmux query (the name, creation time and ownership tag
    of every session in a single list-sessions call). Sessions of other
    environments, and sessions whose ownership cannot be confirmed, are not
    listed. tmux answering with an error (no server) means no sessions."""
    result = _run(["list-sessions", "-F", "#{session_name}|" + _OWNER_FORMAT], check=False)
    if result.returncode != 0:
        return []
    names = []
    for line in result.stdout.splitlines():
        parts = line.rsplit("|", 2)
        if len(parts) != 3:
            continue
        name, created, tag = parts
        if not name.startswith(prefixes):
            continue
        if _ownership(name, created, tag) == "own":
            names.append(name)
    return names


def _list_sessions(prefix: str) -> list[str]:
    return _list_owned_sessions((prefix,))


def _close_session(session_name: str) -> bool:
    """Close a managed session. Returns True if it existed and was closed."""
    session_id = _verified_session_id(session_name)
    if session_id is None:
        return False
    result = _run_unguarded(["kill-session", "-t", session_id], check=False)
    _forget_ownership(session_name)
    if result.returncode != 0:
        if _run_unguarded(["has-session", "-t", session_id], check=False).returncode != 0:
            return False  # the verified session is already gone; whatever now has its name was not touched
        raise TerminalError(f"tmux command failed: kill-session: {result.stderr.strip()}")
    return True


def _wait_for_pattern(
    session_name: str,
    pattern: "re.Pattern[str]",
    timeout: float,
    poll_interval: float = 0.3,
    baseline_text: str | None = None,
) -> str:
    """Poll pane content until `pattern` matches the tail of the captured
    text, or raise TerminalError on timeout. Returns the full captured pane
    text at the moment of the match. Used by the private Discovery
    bootstrap path (see discovery.py) and by _authenticate_managed_session()
    below -- terminal_read()/terminal_send() themselves remain a
    simple, unattended capture/send with no waiting loop.

    `baseline_text`, when given, is the pane content captured *before* the
    command that's now being waited on was sent. A match is only accepted
    once the captured text has actually changed from that baseline --
    otherwise a prompt already sitting in the pane from a *previous*
    command could satisfy `pattern` immediately, before the newly sent
    command has produced any output at all (a stale-prompt race). Omit it
    (the default) only when there is genuinely nothing prior to be stale
    relative to, e.g. a session that was just freshly created."""
    deadline = time.monotonic() + timeout
    last_text = baseline_text or ""
    while time.monotonic() < deadline:
        last_text = _capture_pane(session_name, HISTORY_LIMIT)
        if baseline_text is None or last_text != baseline_text:
            tail = "\n".join(last_text.splitlines()[-5:])
            if pattern.search(tail):
                return last_text
        if _pane_state(session_name) == "exited":
            # The transport has ended and nothing further can ever appear.
            raise TerminalError(f"Session '{session_name}' exited while waiting for expected output.")
        time.sleep(poll_interval)
    raise TerminalError(
        f"Timed out after {timeout:.0f}s waiting for expected output on session '{session_name}'."
    )


# --------------------------------------------------------------------------
# Persistent terminal transcript logging (logs/terminal/<device-id>/*.log)
#
# tmux's own pipe-pane mechanism is the single source of truth for what
# gets logged -- this module never re-renders or duplicates pane content
# into a second log path. Logging is started once, right after a session
# is newly created (never on reuse, since the pipe is already attached to
# that pane for its whole lifetime); tmux pane state remains the runtime
# session SSOT and terminal_read() is unchanged -- these logs are a
# separate, persistent, write-only historical record.
# --------------------------------------------------------------------------


def _device_log_dir(device_name: str) -> Path:
    _validate_identifier(device_name, "Device name")
    return _logs_root() / device_name


def _session_start_timestamp() -> str:
    return datetime.now().strftime(_SESSION_START_FORMAT)


def _unique_log_path(log_dir: Path, timestamp: str) -> Path:
    """The normal filename is `<timestamp>.log`. If two sessions for the
    same device start within the same second, that name would already
    exist -- append the smallest `_2`, `_3`, ... suffix that doesn't,
    rather than silently overwriting/appending to the earlier session's
    log."""
    candidate = log_dir / f"{timestamp}.log"
    suffix = 2
    while candidate.exists():
        candidate = log_dir / f"{timestamp}_{suffix}.log"
        suffix += 1
    return candidate


def _start_session_logging(session_name: str, device_name: str) -> Path:
    log_dir = _device_log_dir(device_name)
    # Private transcript: new directories are created owner-only (0700) and
    # the log file is created owner-only (0600) *before* tmux's `cat >>`
    # ever opens it -- permissions are never widened-then-narrowed. Existing
    # directories/files are left exactly as they are.
    _logs_root().mkdir(mode=0o700, parents=True, exist_ok=True)
    log_dir.mkdir(mode=0o700, exist_ok=True)
    timestamp = _session_start_timestamp()
    while True:
        log_path = _unique_log_path(log_dir, timestamp)
        try:
            fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            continue  # another session of this device took the name first: pick the next suffix
        os.close(fd)
        break
    # -o: only start piping if this pane isn't already being piped. NOTE:
    # on a pane that already has a pipe, `pipe-pane -o` TOGGLES it off
    # (verified on tmux 3.8), and `pipe-pane` without -o replaces the pipe.
    # This is therefore only safe right after session creation, when no
    # pipe exists; it must never be re-run on a live session.
    _run(["pipe-pane", "-o", "-t", session_name, f"cat >> {shlex.quote(str(log_path))}"])
    return log_path


def list_logged_device_ids() -> list[str]:
    """Device IDs that have a valid logging directory under
    logs/terminal/ -- directory-existence based, not log-content based,
    so a device whose logs were all deleted (but whose directory was
    intentionally left behind, see delete_all_device_logs()) is still
    listed, with zero logs. A symlink is never a
    valid device logging directory -- it is
    excluded here, the single SSOT this and every other consumer (`show
    logging`, `delete logging ...`, directory-deletion eligibility) reads
    valid device directories from."""
    logs_root = _logs_root()
    if not logs_root.is_dir():
        return []
    return sorted(
        p.name for p in logs_root.iterdir() if p.is_dir() and not p.is_symlink() and _NAME_RE.match(p.name)
    )


def list_device_logs(device_name: str) -> list[tuple[datetime, str]]:
    """List (session_start, filename) pairs for one device, newest first.

    Returns an empty list for an unknown device or one with no logs yet --
    never raises for that; this is display-only, read-only data. Session
    Start is always derived from the `<timestamp>` prefix, even for a
    collision-suffixed filename (`<timestamp>_2.log`, ...) -- a same-
    second collision is broken by the numeric suffix (higher = later),
    not by filename string order."""
    if not _NAME_RE.match(device_name):
        return []
    log_dir = _device_log_dir(device_name)
    if not log_dir.is_dir():
        return []
    entries = []
    for path in log_dir.iterdir():
        if not path.is_file():
            continue
        match = _LOG_FILENAME_RE.match(path.name)
        if not match:
            continue
        try:
            started = datetime.strptime(match.group(1), _SESSION_START_FORMAT)
        except ValueError:
            continue
        collision_suffix = int(match.group(2)) if match.group(2) else 0
        entries.append((started, collision_suffix, path.name))
    entries.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [(started, name) for started, _collision_suffix, name in entries]


def read_device_log(device_name: str, filename: str) -> str:
    """Read one device's log file by exact filename.

    Fails closed (TerminalError, never a silent guess) unless `device_name`
    is a valid identifier and `filename` is exactly one of that device's own
    already-listed log files -- this rejects path traversal (`../`, an
    absolute path, or any name not matching the fixed `<timestamp>.log`
    format) without needing to special-case those forms individually."""
    if not _NAME_RE.match(device_name):
        raise TerminalError(f"Device '{device_name}' has no terminal logs.")
    valid_filenames = {name for _, name in list_device_logs(device_name)}
    if filename not in valid_filenames:
        raise TerminalError(f"No log file '{filename}' for device '{device_name}'.")
    log_path = _device_log_dir(device_name) / filename
    return log_path.read_text(encoding="utf-8", errors="replace")


# --------------------------------------------------------------------------
# Terminal log deletion (EXEC `delete logging ...`)
#
# Eligibility is defined by reusing list_device_logs() -- the exact same
# enumeration `show logging` uses -- so there is no second log-discovery
# model; what can be deleted never drifts from what is displayed.
#
# Active-writer protection: both a normal production session
# (derive_production_session_name()) and a Discovery bootstrap session
# (derive_discovery_session_name()) attach persistent pipe-pane logging to
# the *same* logs/terminal/<device-id>/ directory, keyed by device name
# only -- see _create_logged_session()/open_device_terminal()/
# open_bootstrap_terminal(). Validation sessions never attach logging at
# all (open_validation_session() never passes log_device_name), so they
# are never a protection concern here. tmux's pipe-pane is attached once
# at session creation and never explicitly detached before the session is
# killed, so an existing session is treated as still actively writing.
#
# The current architecture does not record which exact log file a live
# session is piping to anywhere retrievable after creation (the path is
# computed once in _start_session_logging() and its return value is
# discarded by both callers) -- there is no session-to-log-path registry
# to consult. The only reliable, provable primitive is therefore
# device-level: "does a production or Discovery session for this exact
# device currently exist?". Protection is applied at that granularity,
# deliberately never guessing the exact active file from timestamp,
# filename, size, or modification time (see module docstring for why: it
# would be a guess, not a proof) -- an active device fails closed for
# individual-file deletion, device-all deletion, and (transitively)
# global-all deletion.
# --------------------------------------------------------------------------


def _device_has_active_session(device_name: str) -> bool:
    """True if a production or Discovery bootstrap session for this exact
    device currently exists -- the only two session kinds that ever
    attach persistent logging. This is a read-only check: it never
    creates, closes, or otherwise touches either session."""
    return (
        _session_exists(derive_production_session_name(device_name))
        or _session_exists(derive_discovery_session_name(device_name))
        or _session_exists(derive_tunnel_session_name(device_name))
        or _session_exists(derive_discovery_tunnel_session_name(device_name))
    )


def _eligible_log_files(device_name: str) -> list[Path]:
    """Resolved filesystem paths for device_name's own eligible log files,
    derived from list_device_logs() -- never a second enumeration. A
    symlink is excluded defensively: it is not a persistent log this
    subsystem itself wrote, so it is simply never an eligible deletion
    target (unlinking a symlink only ever removes the link itself, never
    a target it points to, but this keeps deletion scoped to exactly the
    regular files show logging already exposes)."""
    log_dir = _device_log_dir(device_name)
    paths = []
    for _started, filename in list_device_logs(device_name):
        path = log_dir / filename
        if path.is_symlink():
            continue
        paths.append(path)
    return paths


def _unlink_eligible_log(path: Path) -> None:
    """Delete exactly one already-resolved eligible log file. Defense in
    depth beyond the exact-enumeration match that produced `path`: refuse
    anything that is not a plain file confined under LOGS_ROOT (a
    belt-and-suspenders check; a path outside LOGS_ROOT or a non-regular
    file can never actually reach here through the exact-match callers
    below, since every path passed in was built from LOGS_ROOT / a
    listed device / a listed filename)."""
    resolved_root = _logs_root().resolve()
    resolved_path = path.resolve()
    if resolved_root != resolved_path and resolved_root not in resolved_path.parents:
        raise TerminalError("Refusing to delete a file outside the terminal log root.")
    if path.is_symlink() or not path.is_file():
        raise TerminalError("Refusing to delete a non-regular terminal log file.")
    path.unlink()


def _plan_devices(plan: "DeletionPlan") -> dict[str, set[str]]:
    by_device: dict[str, set[str]] = {}
    for path in plan.files:
        by_device.setdefault(path.parent.name, set()).add(path.name)
    for device_name in plan.directories:
        by_device.setdefault(device_name, set())
    return by_device


def _guard_plan(plan: "DeletionPlan") -> "DeletionPlan":
    """Terminal Recording protection: refuse (fail closed) when a recording
    still needs one of the logs, its state is unreadable, or its lock cannot
    be taken within the bounded wait."""
    recording = _recording()
    by_device = _plan_devices(plan)
    with recording.hold_for_deletion(by_device):
        for device_name, names in by_device.items():
            recording.check_log_deletable(device_name, names)
    return plan


@dataclass(frozen=True)
class DeletionPlan:
    """An immutable, comparable snapshot of exactly what one `delete
    logging ...` operation would do -- built by one of the
    build_*_deletion_plan() functions below, applied (unchanged) by
    apply_deletion_plan(). `device_name` is the single targeted device
    for a device-scoped operation, or None for a global one. `files` and
    `directories` are sorted deterministically so two independently-built
    plans for the same real state always compare equal, and the
    confirm-then-re-preflight flow (see cli/main.py) can detect drift by
    simple equality: build once to show the user what will happen, build
    again right after they confirm, and only apply if the two plans are
    identical -- never trusting a stale, possibly-outdated plan."""

    device_name: str | None
    files: tuple[Path, ...]
    directories: tuple[str, ...]


def build_file_deletion_plan(device_name: str, filename: str) -> DeletionPlan:
    """Preflight for `delete logging <device> <log-file>`. Raises
    TerminalError (nothing to plan, nothing deleted) if the filename does
    not exactly match one of that device's own already-listed eligible
    logs, or if the device currently has an active writer (device-level
    fail-closed -- see module docstring above)."""
    if not _NAME_RE.match(device_name):
        raise TerminalError(f"No log file '{filename}' for device '{device_name}'.")
    eligible = {path.name: path for path in _eligible_log_files(device_name)}
    if filename not in eligible:
        raise TerminalError(f"No log file '{filename}' for device '{device_name}'.")
    if _device_has_active_session(device_name):
        raise TerminalError(f"Cannot delete an active terminal log for device '{device_name}'.")
    return _guard_plan(DeletionPlan(device_name, (eligible[filename],), ()))


def build_device_all_deletion_plan(device_name: str) -> DeletionPlan:
    """Preflight for `delete logging <device> all`. Raises TerminalError
    if the device has no eligible logs at all, or if it currently has an
    active writer. The device's own logging *directory* is deliberately
    never part of this plan -- `all` only ever targets files;
    use build_device_directory_deletion_plan() for
    directory removal."""
    if not _NAME_RE.match(device_name):
        raise TerminalError(f"No terminal logs found for device '{device_name}'.")
    targets = _eligible_log_files(device_name)
    if not targets:
        raise TerminalError(f"No terminal logs found for device '{device_name}'.")
    if _device_has_active_session(device_name):
        raise TerminalError(f"Cannot delete all logs for '{device_name}' while a terminal log is active.")
    return _guard_plan(DeletionPlan(device_name, tuple(sorted(targets, key=str)), ()))


def build_device_directory_deletion_plan(device_name: str) -> DeletionPlan:
    """Preflight for `delete logging <device> directory`. Raises
    TerminalError (nothing deleted) if: the device has no valid logging
    directory at all; that directory contains anything other than
    eligible terminal log files (an unknown regular file, a nested
    directory, or any symlink -- including one shaped like a
    '<timestamp>.log' name); or the device currently has an active
    writer. Deliberately non-recursive: this only ever inspects the
    device directory's own direct entries, never descends further."""
    if not _NAME_RE.match(device_name) or device_name not in list_logged_device_ids():
        raise TerminalError(f"No logging directory found for device '{device_name}'.")
    device_dir = _device_log_dir(device_name)
    eligible_names = {path.name for path in _eligible_log_files(device_name)}
    for entry in device_dir.iterdir():
        if entry.is_symlink() or entry.is_dir() or entry.name not in eligible_names:
            raise TerminalError(
                f"Cannot delete logging directory for '{device_name}' because it contains "
                "non-terminal-log entries."
            )
    if _device_has_active_session(device_name):
        raise TerminalError(
            f"Cannot delete logging directory for '{device_name}' while a managed terminal session is still open."
        )
    files = tuple(sorted((device_dir / name for name in eligible_names), key=str))
    return _guard_plan(DeletionPlan(device_name, files, (device_name,)))


def build_global_all_deletion_plan() -> DeletionPlan:
    """Preflight for `delete logging all`. Preflights the WHOLE operation
    before deleting anything: if ANY device targeted by this call (one
    with at least one eligible log) currently has an active writer,
    nothing at all is deleted -- not even the logs of devices that are
    themselves inactive. Device directories are never part of this plan
    (see build_device_all_deletion_plan()'s note -- the same "files
    only" policy applies globally)."""
    all_targets: list[Path] = []
    active_devices: list[str] = []
    for device_name in list_logged_device_ids():
        targets = _eligible_log_files(device_name)
        if not targets:
            continue
        if _device_has_active_session(device_name):
            active_devices.append(device_name)
            continue
        all_targets.extend(targets)
    if active_devices:
        raise TerminalError(
            "Cannot delete all terminal logs while terminal logs are active. "
            "Close or wait for the active sessions first."
        )
    if not all_targets:
        raise TerminalError("No terminal logs found.")
    return _guard_plan(DeletionPlan(None, tuple(sorted(all_targets, key=str)), ()))


def build_global_directory_deletion_plan() -> DeletionPlan:
    """Preflight for `delete logging all directory`. Reuses
    build_device_directory_deletion_plan() once per valid device logging
    directory -- the exact same per-device safety checks (active writer,
    unknown entries, symlinks), so there is no duplicated safety logic --
    and lets the first unsafe device's own TerminalError (already naming
    that device) propagate, blocking the entire operation before
    anything is deleted."""
    device_names = list_logged_device_ids()
    if not device_names:
        raise TerminalError("No device logging directories found.")
    all_files: list[Path] = []
    for device_name in device_names:
        plan = build_device_directory_deletion_plan(device_name)
        all_files.extend(plan.files)
    return _guard_plan(DeletionPlan(None, tuple(sorted(all_files, key=str)), tuple(sorted(device_names))))


def _rmdir_device_directory(device_name: str) -> None:
    """Remove exactly one now-empty device logging directory. Non-recursive
    (`rmdir`, never `shutil.rmtree`/recursive unlink) -- if the directory
    is not actually empty (an unknown entry appeared after the plan was
    built and applied, which should never happen given a correctly
    re-preflighted plan), this raises OSError rather than silently
    removing unexpected contents. Defense in depth beyond the exact-name
    match that produced this call: refuse anything that is not a direct,
    non-symlink child of LOGS_ROOT."""
    device_dir = _device_log_dir(device_name)
    resolved_root = _logs_root().resolve()
    resolved_dir = device_dir.resolve()
    if resolved_dir.parent != resolved_root:
        raise TerminalError("Refusing to remove a directory outside the terminal log root.")
    if device_dir.is_symlink() or not device_dir.is_dir():
        raise TerminalError("Refusing to remove a non-directory terminal log path.")
    device_dir.rmdir()


def apply_deletion_plan(plan: DeletionPlan) -> None:
    """Apply an already-built, already-reconfirmed DeletionPlan: unlink
    every planned file, then rmdir every planned (now-empty) device
    directory. Callers (cli/main.py) are responsible for confirmation and
    for re-building the plan immediately beforehand to catch drift -- see
    module docstring's re-preflight requirement; this function itself
    performs no confirmation and no additional safety checks beyond what
    _unlink_eligible_log()/_rmdir_device_directory() always enforce."""
    recording = _recording()
    by_device = _plan_devices(plan)
    with recording.hold_for_deletion(by_device):
        for device_name, names in by_device.items():
            recording.check_log_deletable(device_name, names)
        for path in plan.files:
            _unlink_eligible_log(path)
        for device_name in plan.directories:
            _rmdir_device_directory(device_name)


# --------------------------------------------------------------------------
# Transport command construction
# --------------------------------------------------------------------------


def _require_binary(binary: str) -> None:
    if shutil.which(binary) is None:
        raise TerminalError(f"The '{binary}' binary is not available on this system.")


# Runtime guard (code constant, deliberately not readable from environment
# variables, YAML, the CLI or MCP arguments): telnet through an SSH jump host
# (local port forwarding) stays disabled until the tunnel safety acceptance
# conditions in SECURITY.md ("Telnet via jump host") are all met.
TELNET_VIA_JUMP_ENABLED = True


def _ssh_target(config: dict, default_port: int) -> tuple[str, int]:
    address = config.get("address")
    if not address:
        raise TerminalError("Device configuration is missing 'address'.")
    port = config.get("port", default_port)
    username = config.get("username")
    try:
        connection_safety.validate_host(address)
        port = connection_safety.validate_port(port)
        if username:
            connection_safety.validate_username(username)
    except connection_safety.UnsafeConnectionValue as exc:
        raise TerminalError(f"Unsafe connection value in device configuration: {exc}.") from None
    target = f"{username}@{address}" if username else str(address)
    return target, port


def _isolate_ssh_command(command: list[str]) -> list[str]:
    """Test-only: when an isolated runtime is installed (never in
    production), route ssh through the forced wrapper with the mandatory
    isolation options. Without a runtime the command is returned unchanged."""
    runtime = ssh_isolation.active_runtime()
    if runtime is None:
        return command
    return [runtime.wrapper("ssh"), *ssh_isolation.required_ssh_args(runtime), *command[1:]]


def _ssh_base_argv() -> list[str]:
    """Executable (+ mandatory isolation options under a test runtime) for an
    ssh child started by ProxyCommand. Production: the resolved absolute ssh."""
    runtime = ssh_isolation.active_runtime()
    if runtime is not None:
        return [runtime.wrapper("ssh"), *ssh_isolation.required_ssh_args(runtime)]
    return [_resolve_ssh_binary()]


# Every SSH hop of every terminal this module starts is verified strictly
# against the product known_hosts + the user's known_hosts (no yes/no prompt
# that could be answered by the AI through terminal_send, never `accept-new`
# on a credential-carrying connection, no multiplexing). A host that is not
# registered yet was TOFU-registered *before* this connection by
# `_ensure_host_keys()` (authentication-free probe, key persisted first); an
# existing key is never replaced here -- replacement is the human CLI's job.
def _strict_host_key_opts() -> list[str]:
    return hostkey_tofu.strict_opts()


def _ensure_host_keys(device_name: str, device_config: dict) -> None:
    """TOFU for the SSH hops (jump server and/or target) of a device that is
    defined in the active access-info. Registered hops are never probed.
    Failure is fail-closed: no connection (and so no credential) follows."""
    if device_config.get("transport") not in ("ssh", "telnet"):
        return
    try:
        hostkey_tofu.ensure_trusted(device_name, device_config)
    except hostkey_tofu.HostKeyError as exc:
        raise TerminalError(f"Device '{device_name}': {exc} Nothing was sent.") from None


def _build_transport_command(device_config: dict) -> tuple[str, list[str]]:
    """Single lowest-level builder of every ssh/telnet argv (managed
    terminals and Discovery both pass through here), so the telnet-via-jump
    guard below cannot be bypassed by a different caller.

    SSH always uses StrictHostKeyChecking=yes on every hop. With a jump host
    the jump hop is a structured `-o ProxyCommand=ssh ... -W %h:%p` child
    because OpenSSH's `-J` child does not inherit a command-line
    StrictHostKeyChecking (OpenSSH 10.3: an unknown jump key still prompted)."""
    transport = device_config.get("transport")
    address = device_config.get("address")
    if not address:
        raise TerminalError("Device configuration is missing 'address'.")
    jump_host = device_config.get("jump_host_config")

    if transport == "telnet":
        if jump_host is not None:
            # The tunnel pane and TCP ownership check are not wired in, so
            # even with the constant True this path stays closed.
            raise TerminalError("telnet via jump host is not enabled")
        try:
            connection_safety.validate_host(address)
            port = connection_safety.validate_port(device_config.get("port", 23))
        except connection_safety.UnsafeConnectionValue as exc:
            raise TerminalError(f"Unsafe connection value in device configuration: {exc}.") from None
        _require_binary("telnet")
        return transport, ["telnet", str(address), str(port)]

    if transport == "ssh":
        _require_binary("ssh")
        target, port = _ssh_target(device_config, 22)
        command = ["ssh", *_strict_host_key_opts()]
        if jump_host is not None:
            jump_target, jump_port = _ssh_target(jump_host, 22)
            child = [*_ssh_base_argv(), *_strict_host_key_opts(), "-W", "%h:%p", "-p", str(jump_port), jump_target]
            command += ["-o", "ProxyCommand=" + " ".join(shlex.quote(part) for part in child)]
        command += ["-p", str(port), target]
        return transport, _isolate_ssh_command(command)

    raise TerminalError(f"Unsupported transport '{transport}'. Expected 'ssh' or 'telnet'.")


# --------------------------------------------------------------------------
# Private managed-terminal SSH authentication
#
# Closes the gap between "native SSH session created" and "usable for
# terminal_send()/terminal_read()" for a password-authenticated device:
# previously, terminal_open() never automated a password prompt at all
# (only Discovery's separate bootstrap login did), leaving the AI/human to
# discover and answer it interactively -- but the whole point of a
# *managed* device's private access-info is that the password already
# belongs to Network Lab MCP, not the AI. This reuses
# resolve_target_password_prompt() (above) unchanged, so the exact same
# jump-host/ambiguous-prompt fail-closed rule Discovery already relies on
# protects managed opens too -- never a second, independently-written
# password-prompt parser.
#
# Deliberately transport-level, not device-CLI-specific (never parses an
# IOS XR/any other vendor prompt): the only things ever recognized here
# are OpenSSH's own password prompt and a small, stable set of OpenSSH's
# own authentication-failure messages. This keeps it safe for every
# device type terminal_open() supports, not just IOS XR, and matches the
# project's existing "Claude reads the pane" model for anything beyond
# that -- if no password prompt or failure ever appears (key/agent auth,
# a host-key confirmation prompt, a slow connection, telnet), this
# function does nothing further and normal interactive use proceeds
# unaffected.
# --------------------------------------------------------------------------

# Bounded waits, deliberately separate constants from Discovery's own
# LOGIN_TIMEOUT_SECONDS/COMMAND_TIMEOUT_SECONDS (do not change Discovery's
# existing timeouts) -- similar order of magnitude,
# tuned for one interactive terminal_open() MCP call rather than an
# unattended multi-command bootstrap collection.
_MANAGED_LOGIN_TIMEOUT_SECONDS = 15
_MANAGED_AUTH_SETTLE_TIMEOUT_SECONDS = 15

# A small, stable set of OpenSSH client-side (never device-CLI) messages
# that unambiguously mean authentication did not succeed. Deliberately not
# extended to generic device-CLI error text -- see module docstring above.
_SSH_AUTH_FAILURE_RE = re.compile(
    r"Permission denied|Authentication failed|Connection closed by|Connection refused|"
    r"Connection timed out|Host key verification failed",
    re.IGNORECASE,
)
# re.MULTILINE + re.IGNORECASE re-applied on the combined pattern: both
# flags are set individually on PASSWORD_PROMPT_RE/
# _SSH_AUTH_FAILURE_RE, but combining their `.pattern` text into a new
# re.compile() call does not carry those flags forward -- without
# re.MULTILINE here, `$` only anchors to the true end of the whole
# captured string, so a match on a line that is not the very last line at
# capture time (e.g. once something else has already been appended after
# it) silently fails.
_MANAGED_LOGIN_WAIT_RE = re.compile(
    f"(?:{PASSWORD_PROMPT_RE.pattern})|(?:{_SSH_AUTH_FAILURE_RE.pattern})", re.MULTILINE | re.IGNORECASE
)
# Matches literally any visible content -- used only together with
# _wait_for_pattern()'s own baseline-diff requirement, so this really means
# "wait until the pane changes at all", with no vendor-specific assumption
# about what the new content looks like.
_ANY_VISIBLE_CONTENT_RE = re.compile(r"\S")


def _last_nonblank_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line
    return ""


# OpenSSH keyboard-interactive prompt: "(user@host) Password:".
SSH_KBDINT_PASSWORD_PROMPT_RE = re.compile(r"\((?P<hop_user>[^\s@)]+)@(?P<hop_host>[^\s)]+)\) [Pp]assword:\s*$")


def _classify_proxyjump_prompt(device_config: dict, prompt_line: str) -> str:
    """'target', 'jump' or 'unknown' for one password-prompt line of a
    ProxyJump connection. Both the prompting user and host must equal the
    configured values of exactly one hop; anything else (aliases, a hop
    whose user/host equals the other hop's, no user@host in the prompt) is
    'unknown' and the caller fails closed. A matching name is necessary but
    not proof of the authenticating process, hence the surrounding
    send-once and pre-send re-verification."""
    jump = device_config.get("jump_host_config") or {}
    match = SSH_HOP_PASSWORD_PROMPT_RE.search(prompt_line) or SSH_KBDINT_PASSWORD_PROMPT_RE.search(prompt_line)
    if not match:
        return "unknown"
    seen = (match.group("hop_user"), match.group("hop_host"))

    def same(cfg: dict) -> bool:
        user = cfg.get("username")
        return str(cfg.get("address")) == seen[1] and (not user or str(user) == seen[0])

    is_target, is_jump = same(device_config), same(jump)
    if is_target == is_jump:  # neither, or indistinguishable
        return "unknown"
    return "target" if is_target else "jump"


def _wait_after_jump_password(session_name: str, prev_text: str, prompt_line: str) -> tuple[str, str]:
    """Poll after the jump-server password was sent. Returns (text, outcome)
    with outcome 'reprompt' (same prompt again: rejected), 'failure' (an
    OpenSSH failure message appeared), 'next_prompt' (a different password
    prompt, i.e. the target hop) or 'quiet' (no further signal in the
    bounded wait, e.g. the target uses key auth). Occurrence counts, not
    mere presence, are compared so the already-visible old prompt is never
    mistaken for a new one."""
    prev_prompts = prev_text.splitlines().count(prompt_line)
    prev_failures = len(_SSH_AUTH_FAILURE_RE.findall(prev_text))
    deadline = time.monotonic() + _MANAGED_AUTH_SETTLE_TIMEOUT_SECONDS
    text = prev_text
    while time.monotonic() < deadline:
        text = _capture_pane(session_name, HISTORY_LIMIT)
        if text.splitlines().count(prompt_line) > prev_prompts:
            return text, "reprompt"
        if len(_SSH_AUTH_FAILURE_RE.findall(text)) > prev_failures:
            return text, "failure"
        last = _last_nonblank_line(text)
        if last != prompt_line and PASSWORD_PROMPT_RE.search(last):
            return text, "next_prompt"
        if _pane_state(session_name) == "exited":
            return text, "failure"
        time.sleep(0.3)
    return text, "quiet"


def _authenticate_managed_session(
    device_name: str, device_config: dict, session_name: str, *, newly_created: bool
) -> None:
    """Dispatch managed private authentication by transport: `ssh` uses
    `_authenticate_managed_ssh_session()`; `telnet` uses
    `_authenticate_managed_telnet_session()`; any other/unknown transport
    does nothing. Splitting by transport here -- rather than inside one
    large function -- keeps each
    flow's own prompt/failure vocabulary (OpenSSH's for SSH, classic-IOS-
    style for Telnet) from leaking into the other."""
    transport = device_config.get("transport")
    if transport == "ssh":
        _authenticate_managed_ssh_session(device_name, device_config, session_name, newly_created=newly_created)
    elif transport == "telnet":
        _authenticate_managed_telnet_session(device_name, device_config, session_name, newly_created=newly_created)


def _authenticate_jump_stage(
    device_name: str, device_config: dict, session_name: str, text: str, last_line: str
) -> tuple[str, str]:
    """Answer the jump-server password prompt (stage 1 of ProxyJump) at most
    once, only when the prompt is attributable to the jump hop and a jump
    password is configured. Returns the (text, last_line) to continue the
    target stage with. Every failure is a sanitized TerminalError."""
    kind = _classify_proxyjump_prompt(device_config, last_line)
    if kind != "jump":
        return text, last_line  # target prompt (or unknown, rejected by the caller)
    password = (device_config.get("jump_host_config") or {}).get("password")
    if not password:
        raise TerminalError(
            f"Device '{device_name}': cannot safely complete authentication (jump-host password prompt). "
            "Configure a jump-host password, key/agent-based authentication, or answer the prompt manually."
        )
    # Re-verify immediately before sending: the pane must still end in the
    # very same prompt and the process must still be alive (TOCTOU).
    if _pane_state(session_name) == "exited" or _last_nonblank_line(_capture_pane(session_name, HISTORY_LIMIT)) != last_line:
        raise TerminalError(f"Device '{device_name}': session state changed before jump host authentication.")
    _send_secret_text(session_name, password)  # send-once: no code path below sends again
    _send_enter(session_name)
    new_text, outcome = _wait_after_jump_password(session_name, text, last_line)
    if outcome in ("reprompt", "failure"):
        raise TerminalError(f"Device '{device_name}': jump host authentication failed.")
    if outcome == "quiet":
        return new_text, ""  # no further prompt: the jump login progressed
    return new_text, _last_nonblank_line(new_text)


def _authenticate_managed_ssh_session(
    device_name: str, device_config: dict, session_name: str, *, newly_created: bool
) -> None:
    """Complete SSH password authentication for a managed session if (and
    only if) the target's own SSH password prompt is currently, or
    imminently, showing -- never otherwise. Fails closed (TerminalError,
    always sanitized: never includes the password or any other
    access-info content) on a wrong-host/jump-host/ambiguous prompt, a
    missing configured password, a repeated identical prompt after one
    send, or an explicit SSH authentication-failure message. Sends the
    password at most once per call.

    `newly_created` decides how the *first* observation is made, which is
    what keeps an already-authenticated, already-idempotent session
    completely undisturbed: a brand-new
    session's connection is still in flight, so this polls briefly for a
    prompt/failure to first appear; an already-existing session's pane is
    already settled, so this takes exactly one immediate read-only
    capture -- if that does not show a password prompt right now (the
    ordinary case: already authenticated, or showing unrelated output),
    nothing further happens: no send, no wait, no disturbance."""
    if newly_created:
        try:
            text = _wait_for_pattern(session_name, _MANAGED_LOGIN_WAIT_RE, _MANAGED_LOGIN_TIMEOUT_SECONDS)
        except TerminalError:
            return  # no password prompt and no failure signal within the bounded wait -- proceed
    else:
        text = _capture_pane(session_name, HISTORY_LIMIT)

    last_line = _last_nonblank_line(text)
    if not PASSWORD_PROMPT_RE.search(last_line):
        return  # not currently at a password prompt -- nothing to do

    if device_config.get("jump_host_config"):
        text, last_line = _authenticate_jump_stage(device_name, device_config, session_name, text, last_line)
        if not PASSWORD_PROMPT_RE.search(last_line):
            return  # jump login done and no target password prompt followed (key auth etc.)
        if _classify_proxyjump_prompt(device_config, last_line) != "target":
            raise TerminalError(
                f"Device '{device_name}': cannot safely complete authentication (ambiguous password prompt)."
            )

    outcome = resolve_target_password_prompt(device_config, last_line)
    if not outcome.matched_target:
        raise TerminalError(
            f"Device '{device_name}': cannot safely complete authentication ({outcome.reason}). "
            "Configure key/agent-based (non-interactive) SSH authentication, or answer the "
            "prompt manually via terminal_send()/terminal_read()."
        )
    if not outcome.password:
        raise TerminalError(
            f"Device '{device_name}': a password prompt appeared but no private password is "
            "configured in the active access-info definition."
        )

    baseline = text
    _send_secret_text(session_name, outcome.password)
    _send_enter(session_name)
    try:
        settled = _wait_for_pattern(
            session_name, _ANY_VISIBLE_CONTENT_RE, _MANAGED_AUTH_SETTLE_TIMEOUT_SECONDS, baseline_text=baseline
        )
    except TerminalError as exc:
        raise TerminalError(f"Device '{device_name}': timed out waiting for authentication to complete.") from exc

    settled_last_line = _last_nonblank_line(settled)
    if PASSWORD_PROMPT_RE.search(settled_last_line):
        # The same prompt reappeared -- the password was rejected. Never
        # send it again: one attempt per call.
        raise TerminalError(f"Device '{device_name}': SSH authentication failed (password rejected).")
    if _SSH_AUTH_FAILURE_RE.search(settled_last_line) or _SSH_AUTH_FAILURE_RE.search(settled):
        raise TerminalError(f"Device '{device_name}': SSH authentication failed.")
    # Anything else that appeared is treated as authentication having
    # progressed past the password prompt -- matching the project's
    # existing "Claude reads the pane" model for whatever comes next,
    # never a vendor-specific device-prompt parser.


# --------------------------------------------------------------------------
# Private managed-terminal Telnet authentication
#
# Closes the last transport inconsistency: SSH managed sessions and
# Discovery's own Telnet login (discovery._login_ios_style()) both
# already authenticate privately -- managed Telnet sessions did not. A
# real Claude Code -> Network Lab MCP acceptance test hit this
# exact gap on a real LegacyRouter-style device: terminal_open() reached
# "Password:" over Telnet and simply stopped, leaving the AI to ask a
# human for the password.
#
# Deliberately narrow, matching this project's real target (Cisco IOS-
# style Telnet lab sessions, e.g. LegacyRouter): only an optional "Username:"
# prompt followed by "Password:" is ever answered, each at most once, and
# only the shared IOS_STYLE_PROMPT_RE exec-prompt shape counts as having
# reached a usable terminal -- not a generic interactive-login framework,
# not TACACS/OTP/MFA/enable-password automation, and once that exec prompt
# is reached this stops watching entirely (never a persistent prompt-
# answering loop over the life of the session). Reuses
# resolve_target_password_prompt() unchanged for the password itself: a
# Telnet device structurally cannot have a jump_host_config (lab.py's
# schema validation requires transport 'ssh' for that), so its "no
# jump_host_config -> unambiguous" branch already answers a Telnet
# password prompt correctly with no Telnet-specific attribution logic.
# --------------------------------------------------------------------------

# A small, stable set of classic-IOS-style Telnet login-failure text --
# deliberately not a large error-string catalog (see module docstring
# above): observed directly against a real device during this feature's
# own development ("% Bad passwords", "Connection closed by foreign
# host." after repeated bad attempts) plus the commonly documented
# "% Login invalid". Never a generic device-CLI error catalog -- this is
# specifically about Telnet *login* failing, nothing else.
_TELNET_AUTH_FAILURE_RE = re.compile(
    r"%\s*Bad passwords|%\s*Login invalid|Connection closed by foreign host",
    re.IGNORECASE,
)
# re.MULTILINE + re.IGNORECASE re-applied on the combined pattern -- see
# _MANAGED_LOGIN_WAIT_RE's own comment above for why this is required, not
# optional.
_TELNET_MANAGED_LOGIN_WAIT_RE = re.compile(
    f"(?:{USERNAME_PROMPT_RE.pattern})|(?:{PASSWORD_PROMPT_RE.pattern})|(?:{IOS_STYLE_PROMPT_RE.pattern})|"
    f"(?:{IOSXR_PROMPT_RE.pattern.replace('(?P<hostname>', '(')})|(?:{_TELNET_AUTH_FAILURE_RE.pattern})",
    re.MULTILINE | re.IGNORECASE,
)


def _is_iosxr_device(device_config: dict) -> bool:
    return str(device_config.get("type") or "").strip().lower().replace("-", "").replace("_", "") == "iosxr"


def _authenticate_managed_telnet_session(
    device_name: str, device_config: dict, session_name: str, *, newly_created: bool, pre_send_check=None
) -> None:
    """Complete classic-IOS-style Telnet login for a managed session if
    (and only if) it is currently, or imminently, sitting at a bounded
    Username:/Password: login prompt -- never otherwise. Fails closed
    (TerminalError, always sanitized: never includes the username,
    password, or any other access-info content) on a missing configured
    username/password, a repeated identical prompt after one send, or an
    explicit Telnet login-failure message. Sends the username (if
    prompted) and the password each at most once per call.

    `newly_created` mirrors `_authenticate_managed_ssh_session()`'s own
    contract exactly, for the same reason: a brand-new session's Telnet
    connection is still in flight (and may still be printing transport
    preamble text like "Trying .../Connected to.../Escape character is
    '^]'." -- never mistaken for login completion, since none of it
    matches the bounded login/failure patterns below), so this polls
    briefly for a recognizable state to first appear; an already-existing
    session's pane is already settled, so this takes exactly one
    immediate read-only capture -- if that is not clearly a Username:/
    Password: prompt right now, nothing further happens at all (no
    guessing at ambiguous CLI output)."""
    if newly_created:
        try:
            text = _wait_for_pattern(session_name, _TELNET_MANAGED_LOGIN_WAIT_RE, _MANAGED_LOGIN_TIMEOUT_SECONDS)
        except TerminalError:
            return  # no recognizable login/prompt/failure state within the bounded wait -- proceed
    else:
        text = _capture_pane(session_name, HISTORY_LIMIT)

    last_line = _last_nonblank_line(text)

    if USERNAME_PROMPT_RE.search(last_line):
        username = device_config.get("username")
        if not username:
            raise TerminalError(
                f"Device '{device_name}': a username prompt appeared but no username is configured "
                "in the active access-info definition."
            )
        if pre_send_check is not None:
            pre_send_check()
        _send_secret_text(session_name, str(username))
        _send_enter(session_name)
        try:
            text = _wait_for_pattern(
                session_name, _TELNET_MANAGED_LOGIN_WAIT_RE, _MANAGED_LOGIN_TIMEOUT_SECONDS, baseline_text=text
            )
        except TerminalError as exc:
            raise TerminalError(
                f"Device '{device_name}': timed out waiting for a response after the username."
            ) from exc
        last_line = _last_nonblank_line(text)

    if not PASSWORD_PROMPT_RE.search(last_line):
        if _TELNET_AUTH_FAILURE_RE.search(text):
            raise TerminalError(f"Device '{device_name}': Telnet login failed.")
        return  # not currently at a password prompt -- nothing to do

    outcome = resolve_target_password_prompt(device_config, last_line)
    if not outcome.matched_target:
        raise TerminalError(
            f"Device '{device_name}': cannot safely complete authentication ({outcome.reason})."
        )
    if not outcome.password:
        raise TerminalError(
            f"Device '{device_name}': a password prompt appeared but no private password is "
            "configured in the active access-info definition."
        )

    baseline = text
    if pre_send_check is not None:
        pre_send_check()
    _send_secret_text(session_name, outcome.password)
    _send_enter(session_name)
    try:
        settled = _wait_for_pattern(
            session_name, _TELNET_MANAGED_LOGIN_WAIT_RE, _MANAGED_AUTH_SETTLE_TIMEOUT_SECONDS, baseline_text=baseline
        )
    except TerminalError as exc:
        raise TerminalError(f"Device '{device_name}': timed out waiting for authentication to complete.") from exc

    settled_last_line = _last_nonblank_line(settled)
    if IOS_STYLE_PROMPT_RE.search(settled_last_line):
        return  # success -- reached the device's own exec prompt
    if _is_iosxr_device(device_config) and IOSXR_PROMPT_RE.search(settled_last_line):
        return  # success -- reached the IOS XR exec prompt (device type is configured as iosxr)
    if PASSWORD_PROMPT_RE.search(settled_last_line):
        # The same prompt reappeared -- the password was rejected. Never
        # send it again: one attempt per call.
        raise TerminalError(f"Device '{device_name}': Telnet authentication failed (password rejected).")
    if _TELNET_AUTH_FAILURE_RE.search(settled):
        raise TerminalError(f"Device '{device_name}': Telnet authentication failed.")
    # Unlike SSH's more lenient "anything else counts as progress" model,
    # Telnet requires positively reaching the known exec-prompt shape --
    # the narrower, already-proven signal Discovery's own Telnet login
    # relies on (see IOS_STYLE_PROMPT_RE's own docstring) -- rather than
    # assuming an unrecognized response means success.
    raise TerminalError(f"Device '{device_name}': did not reach a device prompt after Telnet login.")


# --------------------------------------------------------------------------
# Privileged EXEC ("enable") authentication for Cisco IOS / IOS XE
#
# Runs only for a NEW managed/Discovery session this process just created,
# only for device type ios/iosxe, and only when an `enable_password` is
# explicitly configured in the private access-info. Nothing here is ever
# attempted for an existing (reused) session, and nothing ever substitutes
# the login password. Per attempt: at most one `enable` and at most one
# enable-password are sent; any failure is final (no retry), the caller
# closes the session it created.
#
# Safety rules (see SECURITY.md): the exact pane id recorded after an
# ownership check is the only send target; credentials go through the same
# unique-buffer stdin path as every other secret; the password is sent only
# in response to a *new* "Password:" prompt that appeared after `enable`
# was typed; any appearance of the password in the pane afterwards (also
# split across lines) is an unexpected credential echo and always fatal.
# --------------------------------------------------------------------------

ENABLE_CAPABLE_DEVICE_TYPES = frozenset({"ios", "iosxe"})
# Per-stage wait reuses the existing managed-authentication settle bound; the
# whole authentication (both stages) may never exceed twice that. Session
# cleanup afterwards is separate and bounded by tmux's own command timeouts.
ENABLE_STAGE_TIMEOUT_SECONDS = _MANAGED_AUTH_SETTLE_TIMEOUT_SECONDS
ENABLE_TOTAL_TIMEOUT_SECONDS = 2 * ENABLE_STAGE_TIMEOUT_SECONDS
_ENABLE_POLL_SECONDS = 0.2

ENABLE_FAILED_MESSAGE = (
    "Enable authentication failed. Do not retry automatically. "
    "Repeated attempts may trigger device-side authentication lockout. "
    "Ask a human operator to verify the configured enable-password before retrying."
)
ENABLE_ECHO_MESSAGE = "Unexpected credential echo during authentication."
ENABLE_OWNERSHIP_MESSAGE = "Session ownership could not be verified; no credential was sent."

_USER_EXEC_LINE_RE = re.compile(r"^(?P<hostname>[\w.-]+)>\s*$")
_PRIV_EXEC_LINE_RE = re.compile(r"^(?P<hostname>[\w.-]+)#\s*$")
_ANY_EXEC_LINE_RE = re.compile(r"^[\w.-]+(?:\([^)\s]*\))?[#>]\s*$")
_ENABLE_FAILURE_RE = re.compile(
    r"%\s*Bad secrets|%\s*Bad passwords|%\s*Access denied|Authorization failed|%\s*No password set",
    re.IGNORECASE,
)


class EnableState(enum.Enum):
    ENABLE_NOT_STARTED = "ENABLE_NOT_STARTED"
    ENABLE_SENT = "ENABLE_SENT"
    PASSWORD_SENT = "PASSWORD_SENT"
    DONE = "DONE"
    FAILED = "FAILED"


@dataclass
class EnableAttempt:
    """State and counters of one enable authentication attempt. A fresh
    object per attempt; the counters make the "at most once" guarantees
    directly assertable."""

    state: EnableState = EnableState.ENABLE_NOT_STARTED
    enable_sends: int = 0
    password_sends: int = 0


class EnableAuthenticationError(TerminalError):
    """Ordinary, device-level enable failure (rejected, timeout, session
    ended, unexpected prompt). Fixed message only; `reason` is one of a
    small fixed vocabulary and never contains device output."""

    def __init__(self, reason: str):
        super().__init__(ENABLE_FAILED_MESSAGE)
        self.reason = reason


class CredentialEchoError(TerminalError):
    """The configured credential reappeared in the pane. Always fatal."""

    def __init__(self):
        super().__init__(ENABLE_ECHO_MESSAGE)


class PaneOwnershipError(TerminalError):
    """The recorded pane is no longer the verified, owned pane. Fatal."""

    def __init__(self):
        super().__init__(ENABLE_OWNERSHIP_MESSAGE)


def enable_applicable(device_config: dict) -> bool:
    """True only for an ios/iosxe device with an explicitly configured
    enable_password. Device type is never guessed (unset -> False)."""
    from network_lab_mcp import lab  # local import: lab imports terminal

    password = device_config.get("enable_password")
    if not isinstance(password, str) or not password:
        return False
    raw_type = device_config.get("type")
    if raw_type in (None, ""):
        return False
    try:
        return lab.normalize_device_type(str(raw_type)) in ENABLE_CAPABLE_DEVICE_TYPES
    except lab.LabConfigError:
        return False


def _region_after(baseline_prefix: list[str], text: str) -> list[str] | None:
    """Lines of `text` after the unchanged baseline prefix, or None when
    the baseline can no longer be located (scrollback truncation etc.): the
    caller then fails closed instead of guessing what is new."""
    lines = text.splitlines()
    count = len(baseline_prefix)
    if lines[:count] != baseline_prefix:
        return None
    return lines[count:]


def _credential_echoed(region: list[str], password: str) -> bool:
    normalized = "".join(password.split())
    if not normalized:
        return False
    if len(normalized) >= 4:
        # whitespace-insensitive and line-wrap-insensitive (a long echo may
        # be wrapped by the pane or arrive in several chunks)
        return normalized in "".join("".join(line.split()) for line in region)
    # Very short secrets cannot be searched as substrings without matching
    # ordinary text; only a line that is the secret itself, or a prompt line
    # directly followed by it, counts (documented limitation).
    for line in region:
        stripped = line.strip()
        if stripped == password.strip() or stripped.lower().endswith("password:" + password.strip().lower()):
            return True
        if stripped.lower().endswith("password: " + password.strip().lower()):
            return True
    return False


def _last_nonblank(lines: list[str]) -> str:
    for line in reversed(lines):
        if line.strip():
            return line
    return ""


def _pane_identity(session_name: str) -> tuple[str, str]:
    """(pane id, creation-time pane pid) of the verified managed pane. The
    pid is recorded at creation, so a pane id that tmux reuses after a server
    restart still compares unequal to the pane that was verified earlier."""
    pane_id = _managed_pane_target(session_name)
    return pane_id, _pane_option(session_name, _OPT_PANE_PID)


def _pinned_pane_still_owned(session_name: str, identity: tuple[str, str]) -> None:
    ended = False
    current = None
    try:
        current = _pane_identity(session_name)
    except TerminalError:
        ended = True
    if ended:
        raise EnableAuthenticationError("session_ended")
    if current != identity:
        raise PaneOwnershipError()


def wait_for_stable_exec_prompt(session_name: str, timeout: float | None = None) -> tuple[str, str]:
    """Wait (bounded) for a complete classic-IOS exec prompt that stays the
    last line across two consecutive captures. Returns (hostname, "user" |
    "privileged"); raises EnableAuthenticationError otherwise. Read-only."""
    deadline = time.monotonic() + (timeout if timeout is not None else _MANAGED_LOGIN_TIMEOUT_SECONDS)
    previous = None
    while True:
        text = _capture_pane(session_name, HISTORY_LIMIT)
        last = _last_nonblank_line(text)
        match = _USER_EXEC_LINE_RE.match(last) or _PRIV_EXEC_LINE_RE.match(last)
        if match and last == previous:
            return match.group("hostname"), ("user" if last.rstrip().endswith(">") else "privileged")
        previous = last if match else None
        if _pane_state(session_name) == "exited":
            raise EnableAuthenticationError("session_ended")
        if time.monotonic() >= deadline:
            raise EnableAuthenticationError("timeout")
        time.sleep(0.3)


def run_privileged_exec_authentication(
    session_name: str,
    expected_hostname: str,
    enable_password: str,
    *,
    admit=None,
    attempt: EnableAttempt | None = None,
) -> EnableAttempt:
    """Move a freshly logged-in session from the user EXEC prompt
    `<expected_hostname>>` to `<expected_hostname>#`. Raises
    EnableAuthenticationError (ordinary failure), CredentialEchoError or
    PaneOwnershipError (fatal), or whatever `admit` raises (Discovery's
    cancellation). Never retries and never sends anything after a failure.

    `admit()` is called immediately before each send step (the `enable`
    command, then the password); it must raise to refuse, which makes the
    send step not happen."""
    attempt = attempt if attempt is not None else EnableAttempt()
    started = time.monotonic()
    total_deadline = started + ENABLE_TOTAL_TIMEOUT_SECONDS
    failure: BaseException | None = None
    try:
        _enable_flow(session_name, expected_hostname, enable_password, admit, attempt, total_deadline)
    except BaseException as exc:  # noqa: BLE001 - state bookkeeping, re-raised below
        attempt.state = EnableState.FAILED
        failure = exc
    if failure is not None:
        raise failure
    return attempt


def _enable_flow(session_name, expected_hostname, enable_password, admit, attempt, total_deadline) -> None:
    ownership_failed = False
    identity = ("", "")
    try:
        identity = _pane_identity(session_name)
    except TerminalError:
        ownership_failed = True
    if ownership_failed:
        raise PaneOwnershipError()
    pane_id = identity[0]
    if attempt.state is not EnableState.ENABLE_NOT_STARTED:
        raise EnableAuthenticationError("already_attempted")

    base_text = _capture_pane(session_name, HISTORY_LIMIT)
    base_lines = base_text.splitlines()
    last = _last_nonblank(base_lines)
    user_match = _USER_EXEC_LINE_RE.match(last)
    if user_match is None or user_match.group("hostname") != expected_hostname or last != base_lines[-1]:
        raise EnableAuthenticationError("unknown_prompt")
    prefix = base_lines[:-1]

    # ---- stage 1: `enable` ----
    if admit is not None:
        admit()
    _pinned_pane_still_owned(session_name, identity)  # immediately before the send
    attempt.state = EnableState.ENABLE_SENT  # before the send: its outcome may be unknown
    attempt.enable_sends += 1
    _send_text_via_stdin(session_name, "enable", pinned_pane=pane_id)
    _send_enter(session_name, pinned_pane=pane_id)

    stage_deadline = min(time.monotonic() + ENABLE_STAGE_TIMEOUT_SECONDS, total_deadline)
    password_prompt_text = None
    while password_prompt_text is None:
        text = _capture_pane(session_name, HISTORY_LIMIT)
        region = _region_after(prefix, text)
        if region is None:
            raise EnableAuthenticationError("baseline_lost")
        after_command = region[1:]
        last_line = _last_nonblank(after_command)
        if after_command:
            if _ENABLE_FAILURE_RE.search("\n".join(after_command)):
                raise EnableAuthenticationError("rejected")
            priv = _PRIV_EXEC_LINE_RE.match(last_line)
            if PASSWORD_PROMPT_RE.search(last_line) and not _ANY_EXEC_LINE_RE.match(last_line):
                password_prompt_text = text
                break
            if priv is not None:
                if priv.group("hostname") != expected_hostname:
                    raise EnableAuthenticationError("unknown_prompt")
                attempt.state = EnableState.DONE  # privileged without a password prompt
                return
            if _ANY_EXEC_LINE_RE.match(last_line):
                raise EnableAuthenticationError("rejected" if _USER_EXEC_LINE_RE.match(last_line) else "unknown_prompt")
        if _pane_state(session_name) == "exited":
            raise EnableAuthenticationError("session_ended")
        if time.monotonic() >= stage_deadline:
            raise EnableAuthenticationError("timeout")
        time.sleep(_ENABLE_POLL_SECONDS)

    # ---- stage 2: the password, only at the new Password: prompt ----
    if attempt.state is not EnableState.ENABLE_SENT or attempt.password_sends != 0 or not enable_password:
        raise EnableAuthenticationError("invalid_state")
    pw_lines = password_prompt_text.splitlines()
    pw_prefix = pw_lines[:-1]
    prompt_line = _last_nonblank(pw_lines)
    if prompt_line != pw_lines[-1]:
        raise EnableAuthenticationError("unknown_prompt")
    # Re-verify immediately before sending (pane identity, liveness, and
    # that the very same prompt is still the last line).
    recheck = _capture_pane(session_name, HISTORY_LIMIT).splitlines()
    if not recheck or recheck[-1] != prompt_line or recheck[:-1] != pw_prefix:
        raise EnableAuthenticationError("prompt_changed")
    if admit is not None:
        admit()
    _pinned_pane_still_owned(session_name, identity)  # immediately before the send
    attempt.state = EnableState.PASSWORD_SENT  # before the send: the outcome may be unknown
    attempt.password_sends += 1
    _send_text_via_stdin(session_name, enable_password, pinned_pane=pane_id)
    _send_enter(session_name, pinned_pane=pane_id)

    stage_deadline = min(time.monotonic() + ENABLE_STAGE_TIMEOUT_SECONDS, total_deadline)
    while True:
        text = _capture_pane(session_name, HISTORY_LIMIT)
        region = _region_after(pw_prefix, text)
        if region is None:
            raise EnableAuthenticationError("baseline_lost")
        # echo is checked first on every observation: an echo that arrives
        # together with (or just before) a privileged prompt, or a
        # disconnect, is still an echo.
        if _credential_echoed(region, enable_password):
            raise CredentialEchoError()
        after_prompt = region[1:]
        if after_prompt:
            if _ENABLE_FAILURE_RE.search("\n".join(after_prompt)):
                raise EnableAuthenticationError("rejected")
            last_line = _last_nonblank(after_prompt)
            priv = _PRIV_EXEC_LINE_RE.match(last_line)
            if priv is not None:
                if priv.group("hostname") != expected_hostname:
                    raise EnableAuthenticationError("unknown_prompt")
                attempt.state = EnableState.DONE
                return
            if PASSWORD_PROMPT_RE.search(last_line):
                raise EnableAuthenticationError("rejected")  # re-prompt: never answered again
            if _ANY_EXEC_LINE_RE.match(last_line):
                raise EnableAuthenticationError("rejected" if _USER_EXEC_LINE_RE.match(last_line) else "unknown_prompt")
        if _pane_state(session_name) == "exited":
            raise EnableAuthenticationError("session_ended")
        if time.monotonic() >= stage_deadline:
            raise EnableAuthenticationError("timeout")
        time.sleep(_ENABLE_POLL_SECONDS)


def _enable_for_new_managed_session(device_name: str, device_config: dict, session_name: str) -> None:
    """Called from open_device_terminal() for a session this call created
    (never a reused one) after login. No-op unless enable_applicable()."""
    if not enable_applicable(device_config):
        return
    hostname, level = wait_for_stable_exec_prompt(session_name)
    if level == "privileged":
        return  # already privileged: nothing is sent
    run_privileged_exec_authentication(session_name, hostname, device_config["enable_password"])


def authenticate_bootstrap_enable(device_name: str, hostname: str, enable_password: str, *, admit=None) -> EnableAttempt:
    """Discovery entry point: run enable authentication on this device's
    own Discovery session (serialized by that session's lock)."""
    session_name = derive_discovery_session_name(device_name)
    with _session_lock(session_name):
        return run_privileged_exec_authentication(session_name, hostname, enable_password, admit=admit)


# --------------------------------------------------------------------------
# Telnet over an SSH local port forward (logical session = tunnel + device)
#
# One logical Managed Terminal ("LegacyRouter") is two tmux sessions, each created
# through _create_logged_session() so the disconnect-safe launch applies to both (read gate,
# exec, remain-on-exit, pane identity, pipe-pane logging):
#   network-lab-tunnel-<device>  `ssh -N -T -L 127.0.0.1:<port>:<host>:<port>`
#   network-lab-device-<device>  `<abs telnet> -K -E 127.0.0.1 <port>`
# Only the device session is reachable from the MCP tools; the tunnel session
# is internal (its own namespace, derived name, never listed). The jump host
# password is answered once on the tunnel pane after verifying the prompt;
# Telnet credentials are sent only after the established TCP connection is
# proven (twice, plus before each credential) to run between the managed
# telnet process and the managed ssh process.
# --------------------------------------------------------------------------

_OPT_TUNNEL_PORT = "@nlm_tunnel_port"
_OPT_TUNNEL_SESSION = "@nlm_tunnel_session"

_TUNNEL_AUTH_TIMEOUT_SECONDS = 30
_TUNNEL_LISTEN_TIMEOUT_SECONDS = 10
_TUNNEL_CONNECT_TIMEOUT_SECONDS = 10
_TUNNEL_POLL_SECONDS = 0.2
_TUNNEL_PORT_ATTEMPTS = 3
# Dead-peer detection: 3 missed 15s probes (~45s) ends a silently dead tunnel.
_TUNNEL_SERVER_ALIVE_INTERVAL = 15
_TUNNEL_SERVER_ALIVE_COUNT = 3

_TUNNEL_AUTHENTICATED_RE = re.compile(r"Authenticated to \S+|Authentication succeeded", re.IGNORECASE)
_TUNNEL_HOSTKEY_FAILURE_RE = re.compile(
    r"Host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED|No (?:\w+ )?host key", re.IGNORECASE
)
_TUNNEL_PORT_CONFLICT_RE = re.compile(
    r"Address already in use|cannot listen to port|Could not request local forwarding", re.IGNORECASE
)


def _resolve_ssh_binary() -> str:
    found = shutil.which("ssh")
    if not found:
        raise TerminalError("The 'ssh' binary is not available on this system.")
    return found


def _build_tunnel_command(device_config: dict, local_port: int) -> list[str]:
    if ssh_isolation.active_runtime() is not None:
        # The forced test wrapper forbids -L; the tunnel path is not isolated
        # for real-OpenSSH tests, so it must not run under a test runtime.
        raise TerminalError("SSH port-forward tunnels are not available under the isolated test runtime.")
    jump = device_config["jump_host_config"]
    jump_target, jump_port = _ssh_target(jump, 22)
    try:
        dest_host = connection_safety.validate_host(device_config.get("address"))
        dest_port = connection_safety.validate_port(device_config.get("port", 23))
    except connection_safety.UnsafeConnectionValue as exc:
        raise TerminalError(f"Unsafe connection value in device configuration: {exc}.") from None
    forward = f"127.0.0.1:{int(local_port)}:{connection_safety.format_host_for_jump(dest_host)}:{dest_port}"
    return [
        _resolve_ssh_binary(), "-N", "-T",
        "-o", "ExitOnForwardFailure=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
        "-o", "PermitLocalCommand=no", *_strict_host_key_opts(), "-o", "BatchMode=no",
        "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "LogLevel=VERBOSE",
        "-o", f"ServerAliveInterval={_TUNNEL_SERVER_ALIVE_INTERVAL}",
        "-o", f"ServerAliveCountMax={_TUNNEL_SERVER_ALIVE_COUNT}",
        "-L", forward, "-p", str(jump_port), jump_target,
    ]


def _pane_option(session_name: str, option: str) -> str:
    return _run(["show-options", "-w", "-v", "-q", "-t", session_name, option], check=False).stdout.strip()


def _verified_pane_pid(session_name: str) -> int:
    """PID of the session's pane process (the exec'd ssh/telnet), verified
    against tmux's live value so a reused/foreign pane is never trusted."""
    pane_id = _managed_pane_target(session_name)
    recorded = _pane_option(session_name, _OPT_PANE_PID)
    live = _run(["display-message", "-p", "-t", pane_id, "#{pane_pid}"]).stdout.strip()
    if not recorded or recorded != live or not live.isdigit():
        raise TerminalError(f"Session '{session_name}': session identity mismatch.")
    return int(live)


def _close_tunnel_session(tunnel_session: str) -> bool:
    """Close the tunnel session only if its recorded pane identity verifies;
    an unidentifiable session in this namespace is refused, never killed."""
    if not _session_exists(tunnel_session):
        return False
    pane = _run(["list-panes", "-t", tunnel_session, "-F", "#{pane_id}"], check=False).stdout.split()
    if len(pane) != 1 or _pane_option(tunnel_session, _OPT_PANE_ID) != pane[0]:
        raise TerminalError(
            f"Tunnel session '{tunnel_session}' cannot be identified as managed; it was left untouched."
        )
    _run(["kill-session", "-t", tunnel_session])
    return True


def _tunnel_alive(tunnel_session: str) -> bool:
    return _session_exists(tunnel_session) and _pane_state(tunnel_session) == "running"


def _reap_tunnel_if_device_ended(session_name: str) -> None:
    """Telnet ended -> the tunnel must end too (its log is already on disk)."""
    tunnel = _pane_option(session_name, _OPT_TUNNEL_SESSION) if _session_exists(session_name) else ""
    if tunnel and _pane_state(session_name) == "exited":
        try:
            _close_tunnel_session(tunnel)
        except TerminalError:
            pass


def _logical_state(session_name: str) -> str:
    _reap_tunnel_if_device_ended(session_name)
    state = _pane_state(session_name)
    tunnel = _pane_option(session_name, _OPT_TUNNEL_SESSION)
    if state == "running" and tunnel and not _tunnel_alive(tunnel):
        return "exited"
    return state


def _require_logical_session_alive(session_name: str) -> None:
    _reap_tunnel_if_device_ended(session_name)
    tunnel = _pane_option(session_name, _OPT_TUNNEL_SESSION) if _session_exists(session_name) else ""
    if tunnel and _pane_state(session_name) == "running" and not _tunnel_alive(tunnel):
        raise TerminalError(f"Session '{session_name}': tunnel ended; the session can no longer be used.")


def _tunnel_failure_reason(text: str) -> str:
    if _TUNNEL_HOSTKEY_FAILURE_RE.search(text):
        return "host key verification failed"
    if re.search(r"Permission denied|Authentication failed", text, re.IGNORECASE):
        return "jump host authentication failed"
    return "tunnel establishment failed"


class _PortConflict(Exception):
    pass


def _establish_tunnel(device_name: str, device_config: dict, tunnel_session: str, port: int) -> int:
    """Create the tunnel session and drive it to *ready*. Returns the tunnel
    (ssh) pid. Ready = pane alive, SSH authentication logged, and the managed
    ssh pid is the sole owner of the 127.0.0.1:<port> listener."""
    jump = device_config["jump_host_config"]
    _create_logged_session(tunnel_session, device_name, _build_tunnel_command(device_config, port))
    try:
        _run(["set-option", "-w", "-t", tunnel_session, _OPT_TUNNEL_PORT, str(port)])
        pid = _verified_pane_pid(tunnel_session)
        deadline = time.monotonic() + _TUNNEL_AUTH_TIMEOUT_SECONDS
        sent_prompt = ""
        authenticated = False
        while time.monotonic() < deadline:
            text = _capture_pane(tunnel_session, HISTORY_LIMIT)
            if _pane_state(tunnel_session) == "exited":
                text = _capture_pane(tunnel_session, HISTORY_LIMIT)  # final output (the pane may have just died)
                if _TUNNEL_PORT_CONFLICT_RE.search(text) and authenticated_text(text):
                    raise _PortConflict()
                raise TerminalError(f"Device '{device_name}': {_tunnel_failure_reason(text)}.")
            if _TUNNEL_HOSTKEY_FAILURE_RE.search(text):
                raise TerminalError(f"Device '{device_name}': host key verification failed.")
            last = _last_nonblank_line(text)
            if PASSWORD_PROMPT_RE.search(last):
                if sent_prompt:
                    if text.splitlines().count(sent_prompt) > 1 or last != sent_prompt:
                        raise TerminalError(f"Device '{device_name}': jump host authentication failed.")
                else:
                    _answer_tunnel_prompt(device_name, jump, tunnel_session, last)
                    sent_prompt = last
            if authenticated_text(text):
                authenticated = True
                try:
                    tunnel_safety.verify_listener(
                        tunnel_safety.run_lsof(), tunnel_port=port, managed_ssh_pids=frozenset({pid})
                    )
                    return pid
                except tunnel_safety.TunnelSafetyError:
                    pass  # not listening yet (or not provably ours): keep waiting, fail at the deadline
            time.sleep(_TUNNEL_POLL_SECONDS)
        raise TerminalError(
            f"Device '{device_name}': "
            + ("tunnel ownership could not be verified." if authenticated else "tunnel establishment failed.")
        )
    except BaseException:
        try:
            _close_tunnel_session(tunnel_session)
        except TerminalError:
            pass
        raise


def authenticated_text(text: str) -> bool:
    return bool(_TUNNEL_AUTHENTICATED_RE.search(text))


def _answer_tunnel_prompt(device_name: str, jump: dict, tunnel_session: str, prompt_line: str) -> None:
    """The only prompt a direct `ssh jump` can show is the jump hop's own.
    Require its identity to match the configured jump user/address, then send
    the jump password exactly once (the caller never calls this twice)."""
    match = SSH_HOP_PASSWORD_PROMPT_RE.search(prompt_line) or SSH_KBDINT_PASSWORD_PROMPT_RE.search(prompt_line)
    user = jump.get("username")
    if not match or match.group("hop_host") != str(jump.get("address")) or (
        user and match.group("hop_user") != str(user)
    ):
        raise TerminalError(
            f"Device '{device_name}': cannot safely complete authentication (ambiguous password prompt)."
        )
    password = jump.get("password")
    if not password:
        raise TerminalError(
            f"Device '{device_name}': cannot safely complete authentication (jump-host password prompt)."
        )
    if _pane_state(tunnel_session) == "exited" or _last_nonblank_line(
        _capture_pane(tunnel_session, HISTORY_LIMIT)
    ) != prompt_line:
        raise TerminalError(f"Device '{device_name}': session state changed before jump host authentication.")
    _send_secret_text(tunnel_session, password)
    _send_enter(tunnel_session)


def _open_telnet_via_jump(
    device_name: str, device_config: dict, session_name: str, *, discovery: bool = False, rec=None
) -> dict:
    """Caller holds the device session lock. `discovery=True` uses the
    Discovery namespaces and never reuses an existing session."""
    if not TELNET_VIA_JUMP_ENABLED:
        raise TerminalError("telnet via jump host is not enabled")
    try:
        client = tunnel_safety.resolve_telnet_client()
    except tunnel_safety.TunnelSafetyError as exc:
        raise TerminalError(str(exc)) from None  # before any tunnel is started
    jump = device_config["jump_host_config"]
    if str(jump.get("address")) == str(device_config.get("address")):
        raise TerminalError(f"Device '{device_name}': jump host and device must differ.")
    tunnel_session = (
        derive_discovery_tunnel_session_name(device_name) if discovery else derive_tunnel_session_name(device_name)
    )
    auth_config = {k: v for k, v in device_config.items() if k != "jump_host_config"}

    if discovery:
        _close_session(session_name)  # Discovery never reuses a stale bootstrap session
        _close_tunnel_session(tunnel_session)
    if _session_exists(session_name):
        if _logical_state(session_name) == "running" and _pane_option(session_name, _OPT_TUNNEL_SESSION) == tunnel_session:
            return _reuse_telnet_via_jump(device_name, auth_config, session_name, tunnel_session)
        # Ended (or tunnel-less) logical session: reconnect from scratch.
        _close_for_recreation(device_name, session_name, rec)
        _close_tunnel_session(tunnel_session)
    elif _session_exists(tunnel_session):
        raise TerminalError(
            f"Device '{device_name}': an orphaned tunnel session exists and was not reused; "
            "close it with terminal_close() first."
        )

    bootstrap_created = _ensure_tmux_environment()
    last_error: Exception | None = None
    for _ in range(_TUNNEL_PORT_ATTEMPTS):
        port = tunnel_safety.allocate_loopback_port()
        try:
            tunnel_pid = _establish_tunnel(device_name, device_config, tunnel_session, port)
            break
        except _PortConflict as exc:
            last_error = exc
            continue
        finally:
            if bootstrap_created:
                _kill_session_if_exists(BOOTSTRAP_SESSION)
    else:
        raise TerminalError(f"Device '{device_name}': tunnel establishment failed (local port conflict).") from last_error

    try:
        _create_logged_session(session_name, device_name, tunnel_safety.telnet_argv(client, port))
        _run(["set-option", "-w", "-t", session_name, _OPT_TUNNEL_SESSION, tunnel_session])
        device_pid = _verified_pane_pid(session_name)
        check = _make_ownership_check(port, tunnel_pid, device_pid)
        _wait_for_established_connection(session_name, check)
        _authenticate_managed_telnet_session(
            device_name, auth_config, session_name, newly_created=True, pre_send_check=check
        )
        if _pane_state(session_name) == "exited":
            raise TerminalError(
                f"Device '{device_name}': target unreachable or connection ended before login completed "
                f"({_pane_exit_description(session_name)}). Use terminal_read() for the final output."
            )
    except BaseException:
        _close_session(session_name)
        _close_tunnel_session(tunnel_session)
        raise
    _mark_authenticated(session_name)
    return {"device": device_name, "session_name": session_name, "reused": False, "transport": "telnet"}


def _make_ownership_check(port: int, tunnel_pid: int, device_pid: int):
    """Returns a callable that re-proves, from a fresh lsof snapshot, that the
    telnet process's connection is the very same 4-tuple (and ssh owner) as
    every earlier proof. Any difference or doubt raises."""
    state: dict = {}

    def check() -> None:
        try:
            ident = tunnel_safety.verify_tcp_ownership(
                tunnel_safety.run_lsof(),
                tunnel_port=port,
                managed_ssh_pids=frozenset({tunnel_pid}),
                client_pids=frozenset({device_pid}),
            )
        except tunnel_safety.TunnelSafetyError:
            raise TerminalError("tunnel ownership could not be verified") from None
        if state.setdefault("identity", ident) != ident:
            raise TerminalError("tunnel ownership could not be verified")

    return check


def _wait_for_established_connection(session_name: str, check) -> None:
    deadline = time.monotonic() + _TUNNEL_CONNECT_TIMEOUT_SECONDS
    last: TerminalError | None = None
    while time.monotonic() < deadline:
        try:
            check()
            return
        except TerminalError as exc:
            last = exc
        if _pane_state(session_name) == "exited":
            raise TerminalError("target unreachable: connection ended immediately")
        time.sleep(_TUNNEL_POLL_SECONDS)
    raise last or TerminalError("tunnel ownership could not be verified")


def _reuse_telnet_via_jump(device_name: str, auth_config: dict, session_name: str, tunnel_session: str) -> dict:
    port_text = _pane_option(tunnel_session, _OPT_TUNNEL_PORT)
    if not port_text.isdigit():
        raise TerminalError(f"Device '{device_name}': session identity could not be verified.")
    tunnel_pid = _verified_pane_pid(tunnel_session)
    device_pid = _verified_pane_pid(session_name)
    check = _make_ownership_check(int(port_text), tunnel_pid, device_pid)
    _wait_for_established_connection(session_name, check)
    _authenticate_managed_telnet_session(
        device_name, auth_config, session_name, newly_created=False, pre_send_check=check
    )
    return {"device": device_name, "session_name": session_name, "reused": True, "transport": "telnet"}


# --------------------------------------------------------------------------
# Public production API (used by the terminal_* MCP tools)
# --------------------------------------------------------------------------


def _recording():
    from network_lab_mcp import recording  # lazy: recording imports this module

    return recording


@contextlib.contextmanager
def _recording_lifecycle(device_name: str, session_name: str, *, only_if_dead: bool):
    """Best-effort Recording lock for close/re-creation, taken BEFORE the
    session lock (lock order). Yields the held lock or None; Recording
    problems never refuse or delay the lifecycle operation beyond the bounded
    wait. See docs/terminal_recording_design.md section 5."""
    try:
        rec = _recording()
        needed = rec.peek_recording_active(device_name)
        if needed and only_if_dead:
            needed = _session_exists(session_name) and _pane_state(session_name) == "exited"
    except Exception:  # noqa: BLE001
        needed = False
    if not needed:
        yield None
        return
    with rec.lifecycle_lock(device_name) as held:
        yield held


def _close_for_recreation(device_name: str, session_name: str, rec) -> None:
    if rec is not None:
        _recording().note_termination_intent(device_name, session_name, "session_recreated")
    _close_session(session_name)
    if rec is not None:
        _recording().confirm_termination(device_name, session_name)


def open_device_terminal(device_name: str, device_config: dict) -> dict:
    session_name = derive_production_session_name(device_name)
    with _recording_lifecycle(device_name, session_name, only_if_dead=True) as rec:
        return _open_device_terminal(device_name, device_config, session_name, rec)


def _open_device_terminal(device_name: str, device_config: dict, session_name: str, rec) -> dict:
    """Open (or reuse) the production terminal session for an active-topology device.

    Serialized per-device: a concurrent open/send/read/close for
    this same device waits its turn instead of racing this one's
    check-then-create against it; a different device's call uses a
    different lock and proceeds independently -- so concurrent opens of
    the *same* device can never send its password twice (the second call
    blocks until the first's whole open-and-authenticate sequence
    finishes), while different devices continue to authenticate fully in
    parallel.

    Completes private authentication using the device's own access-info
    credentials if (and only if) a recognized login prompt actually
    appears -- SSH password authentication or Telnet
    username/password login, depending on the device's own
    configured transport; see _authenticate_managed_session()'s own
    docstring for the exact per-transport rules. If *this* call created a
    new session and authentication definitively fails, that now-unusable
    session is closed (never a pre-existing session this call merely
    reused)."""
    with _session_lock(session_name):
        _ensure_host_keys(device_name, device_config)
        if device_config.get("transport") == "telnet" and device_config.get("jump_host_config") is not None:
            return _open_telnet_via_jump(device_name, device_config, session_name, rec=rec)
        transport, command = _build_transport_command(device_config)
        if _session_exists(session_name):
            state = _pane_state(session_name)
            if state == "exited":
                # The connection already ended: never hand a dead pane back
                # as a reusable session. Its transcript is already persisted
                # by the session's own pipe-pane log; remove it and reconnect.
                _close_for_recreation(device_name, session_name, rec)
            elif state == "running" and not _run(
                ["show-options", "-w", "-v", "-q", "-t", session_name, _OPT_PANE_ID], check=False
            ).stdout.strip():
                raise TerminalError(
                    f"Device '{device_name}': an existing session was created by an older version and cannot be "
                    "verified as safe. Close it with terminal_close() and open it again."
                )
        reused = _ensure_managed_session(session_name, command, log_device_name=device_name)
        try:
            _authenticate_managed_session(device_name, device_config, session_name, newly_created=not reused)
            if not reused:
                _enable_for_new_managed_session(device_name, device_config, session_name)
        except BaseException:  # incl. KeyboardInterrupt: never leave a half-authenticated new session behind
            if not reused:
                _close_session(session_name)
            raise
        if not reused and _pane_state(session_name) == "exited":
            # The transport ended before a usable session existed (refused
            # connection, unresolvable name, immediate failure). The exited
            # pane is kept so terminal_read() can show why; sending to it is
            # refused, and the next terminal_open() reconnects.
            raise TerminalError(
                f"Device '{device_name}': the connection ended before login completed "
                f"({_pane_exit_description(session_name)}). Use terminal_read() for the final output, "
                "then terminal_open() to retry."
            )
        if not reused:
            _mark_authenticated(session_name)
        return {
            "device": device_name,
            "session_name": session_name,
            "reused": reused,
            "transport": transport,
        }


def send_to_device(device_name: str, text: str | None, keys: list[str] | None, enter: bool) -> dict:
    """Send input to a device's production session: text, then keys, then Enter
    (in that order). Serialized per-device: see open_device_terminal()."""
    session_name = derive_production_session_name(device_name)
    with _session_lock(session_name):
        _require_logical_session_alive(session_name)
        if text:
            _send_literal_text(session_name, text)
        if keys:
            _send_special_keys(session_name, keys)
        if enter:
            _send_enter(session_name)
        return {"device": device_name, "session_name": session_name}


def read_device(device_name: str, lines: int = DEFAULT_READ_LINES) -> dict:
    """Capture recent pane content from a device's production session.
    Serialized per-device: see open_device_terminal()."""
    session_name = derive_production_session_name(device_name)
    with _session_lock(session_name):
        _reap_tunnel_if_device_ended(session_name)
        content = _capture_pane(session_name, lines)
        return {"device": device_name, "session_name": session_name, "content": content}


def list_device_sessions() -> list[dict]:
    """List managed production sessions (network-lab-device-* namespace only).

    Deliberately not per-device-locked: this is a read-only enumeration
    over whatever tmux reports at the moment it is asked (best-effort,
    matching the pre-existing contract), and tmux's own `list-sessions` is
    already a single atomic query against its server -- serializing it
    against every device's lock would only add contention, not
    correctness."""
    sessions = []
    for session_name in _list_sessions(PRODUCTION_PREFIX):
        sessions.append(
            {
                "device": production_device_name(session_name),
                "session_name": session_name,
                "state": _logical_state(session_name),
            }
        )
    return sessions


def close_device_terminal(device_name: str) -> dict:
    """Close a device's production session. Never touches the validation
    namespace. Serialized per-device: see open_device_terminal()."""
    session_name = derive_production_session_name(device_name)
    with _recording_lifecycle(device_name, session_name, only_if_dead=False) as rec:
        with _session_lock(session_name):
            if rec is not None:
                _recording().note_termination_intent(device_name, session_name, "terminal_close")
            closed = _close_session(session_name)
            _close_tunnel_session(derive_tunnel_session_name(device_name))
            if rec is not None and closed:
                _recording().confirm_termination(device_name, session_name)
            return {"device": device_name, "session_name": session_name, "closed": closed}


# --------------------------------------------------------------------------
# Read-only human observation (`terminal monitor <device-id>`)
#
# Deliberately separate from terminal_read()/read_device(): that is an MCP
# *operation* (part of the interactive AI terminal contract); this is a
# passive, continuously-repeated human view of the exact same production
# session, with its own three-state model (waiting/active/ended) a live
# monitor UI needs and terminal_read() has no reason to expose. Pure
# observation: has-session/list-panes/capture-pane only, in that order,
# never send-keys/new-session/kill-session -- see cli/main.py's monitor UI,
# which never calls anything else here.
#
# Deliberately NOT wrapped in _session_lock(): every call this makes is
# already a plain read (no check-then-act mutation to protect), so the
# only "race" possible is the session disappearing between this
# function's own two tmux calls -- which is exactly the WAITING
# transition the monitor is designed to tolerate (see
# capture_device_terminal_view()'s docstring), not a bug to prevent.
# Holding the per-device lock here would additionally serialize a
# continuously-polling human monitor against the AI's own interactive
# terminal_send()/terminal_read() for that device for no correctness
# benefit -- and since `terminal monitor` normally runs in a separate
# `./run_cli.sh` process with its own empty, process-local lock registry
# (these locks are in-memory, not cross-process), taking the lock
# here could not provide real cross-process exclusion even if it were
# otherwise desirable.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TerminalMonitorSnapshot:
    """One read-only observation of a device's terminal activity, for a
    live human monitor view. `status` is exactly one of:

        "waiting"  neither a production nor a Discovery session currently
                   exists for this device
        "active"   the selected session/pane exists and its process is
                   still running
        "ended"    the selected session/pane exists but its process has
                   exited (tmux's `remain-on-exit`) -- `pane_text` is its
                   last content, not live output

    `source` says which session `status`/`pane_text` describe:
    "managed" (the normal production session), "discovery" (a Discovery
    bootstrap session, in the absence of a managed one), or "none" (status
    is always "waiting" then).

    `pane_text` is the *current visible pane*, not the full scrollback
    transcript (that role belongs to the persistent per-session log file,
    see _start_session_logging()) -- always "" for "waiting"."""

    device_id: str
    status: str
    source: str
    pane_text: str


def _observe_named_session(session_name: str, lines: int) -> tuple[str, str] | None:
    """Read-only has-session/list-panes/capture-pane observation of one
    already-derived session name. Returns None if the session does not
    exist, or on an ordinary transient tmux observation hiccup
    indistinguishable from that (see _pane_state()'s own "unknown" case)
    -- including the target vanishing between the state check and the
    capture (e.g. a concurrent terminal_close()/Discovery cleanup) -- the
    caller's fallback/WAITING handling either way; this never raises for
    that. Otherwise returns (status, pane_text) with status "active" or
    "ended"."""
    try:
        state = _pane_state(session_name)
    except TerminalError:
        return None  # includes a session of another environment: never observed
    if state == "unknown":
        return None
    try:
        pane_text = _capture_pane(session_name, lines)
    except TerminalError:
        return None
    return ("ended" if state == "exited" else "active", pane_text)


def capture_device_terminal_view(device_name: str, lines: int = DEFAULT_READ_LINES) -> TerminalMonitorSnapshot:
    """Observe the currently preferred terminal activity for a device, for
    `terminal monitor`. Never creates, closes, or sends
    anything -- see the module section docstring above.

    Source priority, re-evaluated fresh on every call (so a managed
    session appearing/disappearing, or a Discovery session appearing/
    disappearing, is picked up on the very next observation with no
    special-casing needed):

        managed session > Discovery session > waiting

    A normal managed production session (derive_production_session_name())
    is preferred whenever it exists; only when it does not is a Discovery
    bootstrap session (derive_discovery_session_name()) for the same
    device considered instead -- reusing the exact same SSOT session-name
    helpers and observation primitive (_observe_named_session()) either
    way, never a second implementation. This never creates a Discovery
    session merely by being asked to observe one: discover_topology() (via
    terminal.open_bootstrap_terminal()) remains the only thing that ever
    creates one, and this monitor never delays or blocks its cleanup --
    it is a plain read, so a concurrent kill-session (e.g. Discovery's own
    cleanup) is just the ordinary vanished-target race
    _observe_named_session() already tolerates."""
    managed = _observe_named_session(derive_production_session_name(device_name), lines)
    if managed is not None:
        status, pane_text = managed
        return TerminalMonitorSnapshot(device_name, status, "managed", pane_text)
    discovered = _observe_named_session(derive_discovery_session_name(device_name), lines)
    if discovered is not None:
        status, pane_text = discovered
        return TerminalMonitorSnapshot(device_name, status, "discovery", pane_text)
    return TerminalMonitorSnapshot(device_name, "waiting", "none", "")


def discovery_device_name(session_name: str) -> str:
    """Recover the device name encoded in a Discovery bootstrap session
    name -- the Discovery-namespace counterpart of production_device_name()."""
    if not is_discovery_session(session_name):
        raise TerminalError(f"'{session_name}' is not a Discovery session.")
    return session_name[len(DISCOVERY_PREFIX) :]


def list_monitor_candidate_device_ids() -> list[str]:
    """Device IDs that have a production or Discovery session of this
    environment right now, from a single tmux query (a read-only snapshot for
    `terminal monitor` completion and eligibility; it never inspects pane
    state, and every later operation re-checks ownership itself)."""
    ids = []
    for name in _list_owned_sessions((PRODUCTION_PREFIX, DISCOVERY_PREFIX)):
        if name.startswith(PRODUCTION_PREFIX):
            ids.append(production_device_name(name))
        else:
            ids.append(discovery_device_name(name))
    return ids


def list_discovery_device_ids() -> list[str]:
    """Device IDs that currently have an active Discovery bootstrap
    session. `terminal monitor` target-eligibility use only
    (a device being discovered for the first time may not yet be in the
    committed active topology at all) -- never a public MCP/terminal_*
    surface, and this enumeration itself never creates, closes, or
    observes pane content for anything."""
    return [discovery_device_name(name) for name in _list_sessions(DISCOVERY_PREFIX)]


# --------------------------------------------------------------------------
# Private Discovery bootstrap connectivity (see discovery.py)
#
# Not exposed as an MCP tool and not reachable through terminal_open()'s
# public device-namespace/active-topology restriction, which stays
# completely unchanged. This reuses the exact same session primitives and
# _build_transport_command() (direct SSH and single-hop ProxyJump alike) as
# production, in a structurally separate namespace so a Discovery session
# can never be mistaken for, list alongside, or be closed by any public
# terminal_* tool call.
# --------------------------------------------------------------------------


def authenticate_bootstrap_jump_stage(device_name: str, device_config: dict, text: str, last_line: str) -> tuple[str, str]:
    """Discovery entry to the managed jump-server stage logic
    (_authenticate_jump_stage: attribution by user+address, pre-send
    re-verification, one send). Returns (text, last_line) to continue the
    target stage with; last_line == "" means no further prompt appeared. A
    remaining password prompt must be attributable to the target itself.
    Raises TerminalError (sanitized) otherwise."""
    session_name = derive_discovery_session_name(device_name)
    with _session_lock(session_name):
        text, last_line = _authenticate_jump_stage(device_name, device_config, session_name, text, last_line)
        if last_line and PASSWORD_PROMPT_RE.search(last_line) and _classify_proxyjump_prompt(
            device_config, last_line
        ) != "target":
            raise TerminalError(
                f"Device '{device_name}': cannot safely complete authentication (ambiguous password prompt)."
            )
        return text, last_line


def _expected_ssh_executable() -> str:
    runtime = ssh_isolation.active_runtime()
    if runtime is not None:
        return runtime.wrapper("ssh")
    return _resolve_ssh_binary()


def open_bootstrap_terminal(device_name: str, device_config: dict, *, ssh_command: list[str] | None = None) -> dict:
    """Open a private, temporary session for Discovery only. Always creates
    a fresh session (Discovery never reuses a prior bootstrap session -- see
    close_bootstrap_terminal(), which callers must use once collection for
    that device finishes).

    Serialized per-device, using the Discovery namespace's own
    lock key (structurally distinct from that device's production session
    lock -- see derive_discovery_session_name()) -- one device's parallel
    Discovery collector thread never contends with another device's."""
    session_name = derive_discovery_session_name(device_name)
    with _session_lock(session_name):
        if device_config.get("transport") == "telnet" and device_config.get("jump_host_config") is not None:
            result = _open_telnet_via_jump(device_name, device_config, session_name, discovery=True)
            return {"device": device_name, "session_name": session_name, "transport": result["transport"]}
        _close_session(session_name)  # never reuse a stale bootstrap session
        if ssh_command is not None:
            # Host-key-managed Discovery (human CLI only): a pre-built ssh argv with explicit
            # per-hop StrictHostKeyChecking. Only the pinned ssh executable is accepted.
            if device_config.get("transport") != "ssh" or not ssh_command or Path(ssh_command[0]).resolve() != Path(_expected_ssh_executable()).resolve():
                raise TerminalError("Unsupported host-key-managed command.")
            transport, command = "ssh", list(ssh_command)
        else:
            transport, command = _build_transport_command(device_config)
        _ensure_managed_session(session_name, command, log_device_name=device_name)
        return {"device": device_name, "session_name": session_name, "transport": transport}


def send_to_bootstrap(device_name: str, text: str | None, keys: list[str] | None, enter: bool) -> None:
    session_name = derive_discovery_session_name(device_name)
    with _session_lock(session_name):
        _require_logical_session_alive(session_name)
        if text:
            _send_literal_text(session_name, text)
        if keys:
            _send_special_keys(session_name, keys)
        if enter:
            _send_enter(session_name)


def send_secret_to_bootstrap(device_name: str, secret: str) -> None:
    """Like send_to_bootstrap(), but for credential input only (a Discovery
    login's username or password): types `secret` without ever placing it
    in any subprocess's own argv -- see _send_secret_text()'s own
    docstring. Always followed by Enter, matching every current caller's
    own usage (Discovery answers exactly one line of credential input at a
    time)."""
    session_name = derive_discovery_session_name(device_name)
    with _session_lock(session_name):
        _require_logical_session_alive(session_name)
        _send_secret_text(session_name, secret)
        _send_enter(session_name)


def wait_for_bootstrap_pattern(
    device_name: str, pattern: "re.Pattern[str]", timeout: float, baseline_text: str | None = None
) -> str:
    session_name = derive_discovery_session_name(device_name)
    with _session_lock(session_name):
        return _wait_for_pattern(session_name, pattern, timeout, baseline_text=baseline_text)


def read_bootstrap(device_name: str, lines: int = HISTORY_LIMIT) -> str:
    session_name = derive_discovery_session_name(device_name)
    with _session_lock(session_name):
        return _capture_pane(session_name, lines)


def close_bootstrap_terminal(device_name: str) -> bool:
    session_name = derive_discovery_session_name(device_name)
    with _session_lock(session_name):
        closed = _close_session(session_name)
        _close_tunnel_session(derive_discovery_tunnel_session_name(device_name))
        return closed


# --------------------------------------------------------------------------
# Internal local-validation helpers
#
# Not exposed as MCP tools and not a public transport. These exist only so
# that local validation can exercise the exact same
# session-management primitives used in production, against a safe local
# command instead of `ssh`/`telnet`.
# --------------------------------------------------------------------------


def open_validation_session(validation_id: str, command: list[str]) -> dict:
    session_name = derive_validation_session_name(validation_id)
    reused = _ensure_managed_session(session_name, command)
    return {"validation_id": validation_id, "session_name": session_name, "reused": reused}


def send_to_validation(validation_id: str, text: str | None, keys: list[str] | None, enter: bool) -> dict:
    session_name = derive_validation_session_name(validation_id)
    if text:
        _send_literal_text(session_name, text)
    if keys:
        _send_special_keys(session_name, keys)
    if enter:
        _send_enter(session_name)
    return {"validation_id": validation_id, "session_name": session_name}


def read_validation(validation_id: str, lines: int = DEFAULT_READ_LINES) -> str:
    session_name = derive_validation_session_name(validation_id)
    return _capture_pane(session_name, lines)


def validation_session_exists(validation_id: str) -> bool:
    return _session_exists(derive_validation_session_name(validation_id))


def list_validation_sessions() -> list[str]:
    return _list_sessions(VALIDATION_PREFIX)


def close_validation_session(validation_id: str) -> bool:
    session_name = derive_validation_session_name(validation_id)
    return _close_session(session_name)

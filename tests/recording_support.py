# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Helpers for Terminal Recording tests: real (isolated) tmux sessions running
a local bash, never a real device."""

from __future__ import annotations

import re
import time

from network_lab_mcp import recording, terminal


def wait_until(predicate, timeout=8.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def open_local_session(device: str, command=None) -> str:
    """A managed production session (same creation path as terminal_open:
    gate, pipe-pane logging, identity options) running a local shell, marked
    authenticated like a completed login."""
    session = terminal.derive_production_session_name(device)
    command = command or ["bash", "--noprofile", "--norc"]
    terminal._ensure_managed_session(session, command, log_device_name=device)
    assert wait_until(lambda: terminal._pane_option(session, "@nlm_gate") == "open")
    terminal.send_to_device(device, "PS1='R1# '; clear", None, True)
    assert wait_until(lambda: "R1#" in terminal._capture_pane(session, 5))
    terminal._mark_authenticated(session)
    assert terminal._pane_option(session, "@nlm_auth")
    return session


def log_path(device: str, session: str) -> str:
    return terminal._pane_option(session, "@nlm_log_path")


def marker_printed(log: bytes, marker: str) -> bool:
    """True once `marker` is on an output line of its own in the recorded bytes.

    The typed command is echoed as "... ; echo MARKER" and is logged before the command has run, so the marker
    text alone proves nothing. Only a line holding exactly the marker (preceded and followed by CR or LF) is output.
    Terminal control sequences are deliberately not stripped. A shell with bracketed paste puts them between lines
    (ESC[?2004l, then CR, before the output; ESC[?2004h after the output line's CR LF), so the marker line stays
    delimited by CR/LF. Not observed on this platform's bash 3.2; covered by a synthetic log in the tests."""
    return re.search(rb"[\r\n]" + re.escape(marker.encode()) + rb"[\r\n]", log) is not None


def run_cmd(device: str, session: str, command: str, marker: str) -> None:
    """Send a command and wait until `marker` (printed by it) is on an output line of the log.

    `marker` must be unique within the session's log and must not appear in the command's own output."""
    terminal.send_to_device(device, f"{command}; echo {marker}", None, True)
    path = log_path(device, session)
    assert wait_until(lambda: marker_printed(open(path, "rb").read(), marker))


def log_bytes(device: str, session: str) -> bytes:
    with open(log_path(device, session), "rb") as fh:
        return fh.read()


def fast_sync(monkeypatch):
    monkeypatch.setattr(recording, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(recording, "STABLE_WINDOW", 0.12)
    monkeypatch.setattr(recording, "MAX_WAIT", 1.5)


def cleanup_sessions():
    for name in terminal._list_sessions(terminal.PRODUCTION_PREFIX):
        terminal._close_session(name)


import json
import os
import subprocess
import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parent.parent / "src")

_CHILD = r"""
import json, os, sys, time
sys.path.insert(0, %(src)r)
from pathlib import Path
from network_lab_mcp import recording, terminal
cfg = json.loads(sys.argv[1])
terminal.TMUX_SOCKET_NAME = cfg["socket"]
terminal.LOGS_ROOT = Path(cfg["logs"])
recording.STATE_ROOT = Path(cfg["state"])
if cfg.get("startup"):
    from network_lab_mcp import recording_roots
    os.environ.pop("NETWORK_LAB_RECORDING_ROOTS", None)
    recording_roots.STARTUP = recording_roots.capture(cfg["startup"])
recording.POLL_INTERVAL, recording.STABLE_WINDOW, recording.MAX_WAIT = 0.02, 0.12, 1.5
point = cfg.get("crash")
def fault(name):
    if name == point:
        os._exit(77)
    if name == cfg.get("pause_at"):
        time.sleep(cfg["pause"])
recording._fault_point = fault
while cfg.get("at") and time.time() < cfg["at"]:
    time.sleep(0.002)
if cfg.get("hold"):
    lock = recording.RecordingLock(cfg["device"], 0).acquire()
    print("LOCKED" if lock.held else "NOLOCK", flush=True)
    time.sleep(cfg["hold"])
    sys.exit(0)
res = recording.handle(cfg["device"], cfg["rec"], in_topology=True)
print(json.dumps(res), flush=True)
"""


def child(
    device: str, rec: dict | None, *, crash: str | None = None, hold: float | None = None, wait=True,
    at: float | None = None, pause_at: str | None = None, pause: float = 0.0, startup: str | None = None,
):
    """Run a Recording operation in a separate Python process (separate lock
    registry, real flock), optionally dying hard at a named fault point."""
    cfg = {
        "socket": terminal.TMUX_SOCKET_NAME, "logs": str(terminal.LOGS_ROOT), "state": str(recording.STATE_ROOT),
        "device": device, "rec": rec, "crash": crash, "hold": hold,
        "at": at, "pause_at": pause_at, "pause": pause, "startup": startup,
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD % {"src": _SRC}, json.dumps(cfg)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ.copy(),
    )
    if not wait:
        return proc
    out, err = proc.communicate(timeout=60)
    return proc.returncode, (json.loads(out.strip().splitlines()[-1]) if out.strip().startswith("{") else out), err

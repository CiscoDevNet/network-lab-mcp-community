# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Several real processes race to create and close the same managed session on
one isolated tmux server. The cross-process session lock makes creation happen
exactly once and keeps open/close from interleaving."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from network_lab_mcp import terminal

SRC = str(Path(__file__).resolve().parent.parent / "src")

WORKER = r"""
import json, sys, time
sys.path.insert(0, %(src)r)
from pathlib import Path
from network_lab_mcp import terminal
cfg = json.loads(sys.argv[1])
terminal.TMUX_SOCKET_NAME = cfg["socket"]
terminal.LOGS_ROOT = Path(cfg["logs"])
name = terminal.derive_production_session_name(cfg["device"])
start_at = cfg["at"]
while time.time() < start_at:
    time.sleep(0.001)
out = {}
try:
    with terminal._session_lock(name):
        if cfg["op"] == "open":
            out["reused"] = terminal._ensure_managed_session(name, ["bash", "--noprofile", "--norc"], log_device_name=cfg["device"])
        else:
            out["closed"] = terminal._close_session(name)
except Exception as exc:  # noqa: BLE001
    out["error"] = f"{type(exc).__name__}: {exc}"
print(json.dumps(out))
"""


def spawn(op: str, device: str, logs: Path, at: float) -> subprocess.Popen:
    cfg = {"op": op, "device": device, "socket": terminal.TMUX_SOCKET_NAME, "logs": str(logs), "at": at}
    return subprocess.Popen(
        [sys.executable, "-c", WORKER % {"src": SRC}, json.dumps(cfg)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "LOGS_ROOT", tmp_path / "logs")
    yield tmp_path / "logs"
    for name in terminal._list_sessions(terminal.PRODUCTION_PREFIX):
        terminal._close_session(name)


def results(procs):
    out = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=120)
        assert proc.returncode == 0, stderr
        out.append(json.loads(stdout.strip().splitlines()[-1]))
    return out


def test_concurrent_creation_of_one_session_happens_exactly_once_and_is_owned(logs):
    at = time.time() + 1.5
    out = results([spawn("open", "R1", logs, at) for _ in range(5)])
    assert [o for o in out if "error" in o] == []
    assert sum(1 for o in out if o["reused"] is False) == 1  # exactly one creator; the rest reused
    name = terminal.derive_production_session_name("R1")
    assert terminal._session_exists(name)  # owned by this context: the ownership tag was set by the creator
    assert terminal._list_sessions(terminal.PRODUCTION_PREFIX) == [name]


def test_different_devices_are_created_in_parallel_without_interference(logs):
    at = time.time() + 1.5
    out = results([spawn("open", f"D{i}", logs, at) for i in range(4)])
    assert all(o.get("reused") is False for o in out), out
    assert len(terminal._list_sessions(terminal.PRODUCTION_PREFIX)) == 4


def test_open_and_close_racing_never_leave_an_untagged_or_half_created_session(logs):
    for _ in range(3):
        at = time.time() + 1.0
        procs = [spawn("open", "R1", logs, at), spawn("close", "R1", logs, at), spawn("open", "R1", logs, at)]
        out = results(procs)
        assert [o for o in out if "error" in o] == [], out
        name = terminal.derive_production_session_name("R1")
        listed = terminal._list_sessions(terminal.PRODUCTION_PREFIX)
        assert listed in ([], [name])
        if listed:
            assert terminal._session_exists(name)  # raises if it were untagged or foreign
        for session in listed:
            terminal._close_session(session)

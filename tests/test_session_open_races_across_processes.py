# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Real processes opening the same managed terminal at once, on one isolated tmux
server, through the product's own open and password-authentication flow.

The transport is a local script that stands in for ssh: it asks for a password,
compares it with a synthetic value and records every password it receives. No
device, network or real credential is involved."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from network_lab_mcp import session_locks, terminal

SRC = str(Path(__file__).resolve().parent.parent / "src")
SYNTHETIC_PASSWORD = "synthetic-secret-0000"

FAKE_TRANSPORT = """#!/bin/sh
stty -echo 2>/dev/null
printf "labuser@192.0.2.10's password: "
IFS= read -r pw
if [ "$pw" = "%(password)s" ]; then echo received-correct >> "%(count)s"; printf '\\r\\nR1# '; else echo received-wrong >> "%(count)s"; printf '\\r\\nPermission denied, please try again.\\r\\n'; fi
while IFS= read -r line; do printf '\\r\\nR1# '; done
"""

WORKER = r"""
import json, sys, time
sys.path.insert(0, %(src)r)
from pathlib import Path
from network_lab_mcp import terminal
cfg = json.loads(sys.argv[1])
terminal.TMUX_SOCKET_NAME = cfg["socket"]
terminal.LOGS_ROOT = Path(cfg["logs"])
terminal.SESSION_LOCK_TIMEOUT = cfg.get("lock_timeout", 120)
terminal._ensure_host_keys = lambda *a, **k: None
terminal._build_transport_command = lambda c, **k: ("ssh", [cfg["transport"]])
if cfg.get("slow_tag"):
    real = terminal.tag_session_owner
    def slow(name):
        if name.startswith("network-lab-device-"):  # not the internal keep-alive session
            print("UNTAGGED", flush=True)
            time.sleep(cfg["slow_tag"])
        real(name)
    terminal.tag_session_owner = slow
while time.time() < cfg["at"]:
    time.sleep(0.001)
started = time.time()
out = {}
try:
    out.update(terminal.open_device_terminal(cfg["device"], {
        "transport": "ssh", "address": "192.0.2.10", "username": "labuser", "password": cfg["password"]}))
except Exception as exc:  # noqa: BLE001
    out["error"] = type(exc).__name__ + ": " + str(exc)
out["elapsed"] = time.time() - started
print(json.dumps(out), flush=True)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    monkeypatch.setattr(terminal, "LOGS_ROOT", logs)
    count = tmp_path / "received.txt"
    transport = tmp_path / "fake-transport.sh"
    transport.write_text(FAKE_TRANSPORT % {"password": SYNTHETIC_PASSWORD, "count": count})
    transport.chmod(0o700)
    yield {"logs": logs, "count": count, "transport": transport, "tmp": tmp_path}
    for name in terminal._list_sessions(terminal.PRODUCTION_PREFIX):
        terminal._close_session(name)


def spawn(env, device: str, at: float, **extra) -> subprocess.Popen:
    cfg = {
        "device": device, "socket": terminal.TMUX_SOCKET_NAME, "logs": str(env["logs"]), "at": at,
        "transport": str(env["transport"]), "password": SYNTHETIC_PASSWORD, **extra,
    }
    return subprocess.Popen(
        [sys.executable, "-c", WORKER % {"src": SRC}, json.dumps(cfg)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def collect(proc: subprocess.Popen) -> dict:
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 0, err
    return json.loads(out.strip().splitlines()[-1])


def received(env) -> list[str]:
    return env["count"].read_text().split() if env["count"].exists() else []


def test_simultaneous_opens_in_many_processes_send_the_password_exactly_once(env):
    at = time.time() + 3
    results = [collect(p) for p in [spawn(env, "R1", at) for _ in range(6)]]
    assert all("error" not in r for r in results), results
    assert sorted(r["reused"] for r in results) == [False] + [True] * 5
    assert received(env) == ["received-correct"]  # one login, one password, no wrong or repeated attempt
    assert len([s for s in terminal._list_sessions(terminal.PRODUCTION_PREFIX)]) == 1
    # the password is never left in the pane or in the transcript
    name = terminal.derive_production_session_name("R1")
    assert SYNTHETIC_PASSWORD not in terminal._capture_pane(name, 200)
    for log in (env["logs"]).rglob("*"):
        if log.is_file():
            assert SYNTHETIC_PASSWORD not in log.read_text(errors="replace")


def test_a_late_opener_after_login_reuses_the_session_without_sending_again(env):
    first = collect(spawn(env, "R1", time.time()))
    second = collect(spawn(env, "R1", time.time()))
    assert first["reused"] is False and second["reused"] is True
    assert received(env) == ["received-correct"]


def test_another_process_never_uses_a_session_that_is_still_being_created(env):
    """The creator stops between creating the session and recording its owner. The
    session is not usable, listed or closable by anyone in that window, and a
    second opener waits for the creator instead of using or replacing it."""
    name = terminal.derive_production_session_name("R1")
    creator = spawn(env, "R1", time.time(), slow_tag=2.0)
    assert creator.stdout.readline().strip() == "UNTAGGED"
    assert terminal._session_verdict(name) == "unverified"
    assert terminal._list_sessions(terminal.PRODUCTION_PREFIX) == []
    with pytest.raises(terminal.TerminalError, match="no ownership record"):
        terminal._close_session(name)
    waiter_started = time.time()
    waiter = spawn(env, "R1", time.time())
    created = json.loads(creator.communicate(timeout=120)[0].strip().splitlines()[-1])
    waited = collect(waiter)
    assert "error" not in created and "error" not in waited, (created, waited)
    assert created["reused"] is False and waited["reused"] is True
    assert time.time() - waiter_started >= 1.0  # it did wait for the creator
    assert received(env) == ["received-correct"]
    assert terminal._session_verdict(name) == "own"


def test_a_different_device_is_not_held_up_by_a_busy_one(env):
    busy = terminal.derive_production_session_name("R1")
    path = session_locks.lock_path(terminal._tmux_socket_name(), busy)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         f"import sys,time; sys.path.insert(0,{SRC!r}); from network_lab_mcp import session_locks as s; "
         "l=s.ProcessLock(sys.argv[1],'h'); l.acquire(); print('LOCKED',flush=True); time.sleep(60)", path],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        blocked = spawn(env, "R1", time.time(), lock_timeout=1.0)
        free = collect(spawn(env, "R2", time.time()))
        assert "error" not in free and free["reused"] is False
        refused = collect(blocked)
        assert "in use by another" in refused["error"]
        assert received(env) == ["received-correct"]  # only R2 logged in; R1 never reached a prompt
    finally:
        holder.kill()
        holder.wait(10)


def test_the_read_only_monitor_is_never_held_up_by_a_busy_session(env):
    name = terminal.derive_production_session_name("R1")
    terminal._ensure_managed_session(name, ["bash", "--noprofile", "--norc"], log_device_name="R1")
    path = session_locks.lock_path(terminal._tmux_socket_name(), name)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         f"import sys,time; sys.path.insert(0,{SRC!r}); from network_lab_mcp import session_locks as s; "
         "l=s.ProcessLock(sys.argv[1],'h'); l.acquire(); print('LOCKED',flush=True); time.sleep(60)", path],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        started = time.monotonic()
        snapshot = terminal.capture_device_terminal_view("R1", 20)
        candidates = terminal.list_monitor_candidate_device_ids()
        assert time.monotonic() - started < 5  # observation did not wait for the lock (which is held for a minute)
        assert snapshot is not None and "R1" in candidates
    finally:
        holder.kill()
        holder.wait(10)

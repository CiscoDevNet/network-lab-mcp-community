# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Real processes send to and close the same managed session at the same time
on an isolated tmux server. Every operation takes the cross-process session
lock, so sends never interleave and a close never lands in the middle of one."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from network_lab_mcp import terminal
from tests import recording_support as rs

SRC = str(Path(__file__).resolve().parent.parent / "src")

WORKER = r"""
import json, sys, time
sys.path.insert(0, %(src)r)
from pathlib import Path
from network_lab_mcp import terminal
cfg = json.loads(sys.argv[1])
terminal.TMUX_SOCKET_NAME = cfg["socket"]
terminal.LOGS_ROOT = Path(cfg["logs"])
while time.time() < cfg["at"]:
    time.sleep(0.001)
res = {"ok": 0, "refused": [], "other": []}
if cfg["op"] == "send":
    for i in range(cfg["count"]):
        try:
            terminal.send_to_device("R1", "echo %(tag)s-" + str(cfg["n"]) + "-" + str(i), None, True)
            res["ok"] += 1
        except terminal.TerminalError as exc:
            res["refused"].append(str(exc)[:80])
        except Exception as exc:  # noqa: BLE001
            res["other"].append(f"{type(exc).__name__}: {exc}")
else:
    time.sleep(cfg["delay"])
    try:
        res["closed"] = terminal.close_device_terminal("R1")["closed"]
    except Exception as exc:  # noqa: BLE001
        res["other"].append(f"{type(exc).__name__}: {exc}")
print(json.dumps(res))
"""


def spawn(op, n, logs, at, count=10, delay=0.0):
    cfg = {"op": op, "n": n, "count": count, "delay": delay, "socket": terminal.TMUX_SOCKET_NAME, "logs": str(logs), "at": at}
    code = WORKER % {"src": SRC, "tag": "PX"}
    return subprocess.Popen([sys.executable, "-c", code, json.dumps(cfg)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def finish(procs):
    out = []
    for p in procs:
        stdout, stderr = p.communicate(timeout=180)
        assert p.returncode == 0, stderr
        out.append(json.loads(stdout.strip().splitlines()[-1]))
    return out


@pytest.fixture
def local_session(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "LOGS_ROOT", tmp_path / "logs")
    rs.open_local_session("R1")
    yield tmp_path / "logs"
    rs.cleanup_sessions()


def test_concurrent_sends_from_several_processes_all_succeed_and_arrive_intact(local_session):
    at = time.time() + 1.5
    out = finish([spawn("send", n, local_session, at, count=8) for n in range(4)])
    assert all(o["ok"] == 8 and not o["refused"] and not o["other"] for o in out), out
    session = terminal.derive_production_session_name("R1")
    log = Path(terminal._pane_option(session, "@nlm_log_path")).read_text(errors="replace")
    for n in range(4):
        for i in range(8):
            assert f"PX-{n}-{i}" in log  # every command reached the pane whole


def test_close_racing_with_sends_leaves_no_session_and_only_clean_refusals(local_session):
    at = time.time() + 1.5
    procs = [spawn("send", n, local_session, at, count=20) for n in range(3)] + [spawn("close", 9, local_session, at, delay=0.4)]
    out = finish(procs)
    assert all(not o["other"] for o in out), out  # no crash, no half-state error: only TerminalError refusals
    assert out[-1].get("closed") is True
    assert terminal._list_sessions(terminal.PRODUCTION_PREFIX) == []
    assert not any("belongs to another" in r for o in out for r in o["refused"])

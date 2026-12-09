# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording: genuinely concurrent operations from independent
processes, and availability of the terminal under Recording trouble."""

from __future__ import annotations

import json
import os
import time

import pytest

from network_lab_mcp import lab, mcp_server, recording, terminal
from tests import recording_support as rs
from tests.recording_support import child


@pytest.fixture()
def env(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv(recording.ROOTS_ENV, str(work))
    rs.fast_sync(monkeypatch)
    monkeypatch.setattr(lab, "verify_device_in_active_topology", lambda d: None)
    yield work
    rs.cleanup_sessions()


def rec(device, **kw):
    return mcp_server.terminal_read(device, recording=kw)


def state(device):
    return json.loads(recording._paths(device)[0].read_text())


def run_concurrent(device, rec_args, count, *, pause=1.2):
    """`count` independent processes call the same operation at the same
    wall-clock instant; whoever owns the lock sleeps at `ready` so that the
    others certainly collide with an in-progress save."""
    at = time.time() + 2.5
    procs = [
        child(device, rec_args, wait=False, at=at, pause_at="ready", pause=pause) for _ in range(count)
    ]
    results = []
    for proc in procs:
        out, err = proc.communicate(timeout=90)
        assert proc.returncode == 0, err
        results.append(json.loads(out.strip().splitlines()[-1]))
    return results


@pytest.mark.parametrize("fmt", ["raw", "text"])
def test_simultaneous_stop_from_independent_processes(env, fmt):
    s = rs.open_local_session("R1")
    dest = env / f"c.{fmt}"
    started = rec("R1", action="start", path=str(dest), format=fmt)
    rs.run_cmd("R1", s, "seq 1 500", "CS")
    results = run_concurrent("R1", {"action": "stop"}, 4)

    owners = [r for r in results if r["state"] == "COMPLETED" and r["error_code"] is None]
    busy = [r for r in results if r["error_code"] == "RECORDING_BUSY"]
    assert len(owners) >= 1 and len(owners) + len(busy) == 4, [(r["state"], r["error_code"]) for r in results]
    assert len(busy) >= 2  # the pause guaranteed real contention
    # a late arrival may legitimately read the finished result; it must be the identical one
    final = rec("R1", action="stop")
    assert final["state"] == "COMPLETED"
    for r in owners:
        assert r == final
    # exactly one file, no leftovers, nothing overwritten, nothing duplicated
    assert sorted(p.name for p in env.iterdir()) == [dest.name]
    data = dest.read_bytes()
    assert final["sha256"] == __import__("hashlib").sha256(data).hexdigest() and final["saved_bytes"] == len(data)
    log = rs.log_bytes("R1", s)
    if fmt == "raw":
        assert data == log[final["start_offset"]:final["end_offset"]]
    else:
        assert data.decode().count("\n500\n") == 1 and data.decode().splitlines().count("500") == 1
    assert final["recording_id"] == started["recording_id"] and final["start_offset"] == started["start_offset"]
    persisted = state("R1")
    assert persisted["state"] == "COMPLETED" and persisted["end_offset"] == final["end_offset"]
    assert persisted["stop_requested_offset"] <= persisted["end_offset"]
    # repeating stop changes nothing, and the lock was released
    inode = dest.stat().st_ino
    assert rec("R1", action="stop") == final and dest.stat().st_ino == inode
    lock = recording.RecordingLock("R1", 0).acquire()
    assert lock.held
    lock.release()
    print("NLM_CONCURRENT_STOP", fmt, [(r["state"], r["error_code"]) for r in results])


def test_busy_loser_gets_identical_result_after_owner_finishes(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "b.raw"), format="raw")
    rs.run_cmd("R1", s, "echo BUSY-CASE", "BC")
    owner = child("R1", {"action": "stop"}, wait=False, pause_at="ready", pause=2.0)
    assert rs.wait_until(lambda: state("R1")["state"] == "FINALIZING", timeout=20)
    mid = rec("R1", action="status")  # lock-free, sees the owner's persisted progress
    assert mid["state"] == "FINALIZING" and mid["stop_requested_offset"] is not None
    loser = rec("R1", action="stop")
    assert loser["error_code"] == "RECORDING_BUSY" and loser["state"] == "FINALIZING"
    assert rec("R1", action="start", path=str(env / "n.txt"))["error_code"] == "RECORDING_BUSY"
    out, _ = owner.communicate(timeout=60)
    done = json.loads(out.strip().splitlines()[-1])
    assert done["state"] == "COMPLETED" and done["stop_requested_offset"] == mid["stop_requested_offset"]
    again = rec("R1", action="stop")
    assert again == done  # the identical confirmed result
    assert [p.name for p in env.iterdir()] == ["b.raw"]


def test_simultaneous_stop_never_overwrites_existing_destination(env):
    s = rs.open_local_session("R1")
    dest = env / "keep.txt"
    rec("R1", action="start", path=str(dest))
    rs.run_cmd("R1", s, "echo X", "CX")
    dest.write_text("pre-existing, must survive")
    ino = dest.stat().st_ino
    results = run_concurrent("R1", {"action": "stop"}, 3, pause=0.8)
    codes = sorted(str(r["error_code"]) for r in results)
    assert "DESTINATION_EXISTS" in codes and all(c in ("DESTINATION_EXISTS", "RECORDING_BUSY") for c in codes)
    assert dest.read_text() == "pre-existing, must survive" and dest.stat().st_ino == ino
    assert [p.name for p in env.iterdir()] == ["keep.txt"]
    failed = state("R1")
    assert failed["state"] == "FAILED" and failed["retryable"] is True
    again = rec("R1", action="stop", path=str(env / "ok.txt"))
    assert again["state"] == "COMPLETED"
    assert again["end_offset"] == failed["end_offset"] and again["stop_requested_offset"] == failed["stop_requested_offset"]


def test_simultaneous_start_from_processes_yields_one_recording(env):
    s = rs.open_local_session("R1")
    at = time.time() + 2.5
    procs = [
        child("R1", {"action": "start", "path": str(env / f"s{i}.txt")}, wait=False, at=at) for i in range(4)
    ]
    results = [json.loads(p.communicate(timeout=90)[0].strip().splitlines()[-1]) for p in procs]
    started = [r for r in results if r["error_code"] is None]
    assert len(started) == 1, [(r["state"], r["error_code"]) for r in results]
    assert all(r["error_code"] in ("RECORDING_BUSY", "RECORDING_ALREADY_ACTIVE") for r in results if r is not started[0])
    assert state("R1")["recording_id"] == started[0]["recording_id"]


# ----------------------- availability of the terminal under Recording trouble


def _patch_open(monkeypatch):
    monkeypatch.setattr(terminal, "_ensure_host_keys", lambda *a, **k: None)
    monkeypatch.setattr(terminal, "_authenticate_managed_session", lambda *a, **k: None)
    monkeypatch.setattr(terminal, "_enable_for_new_managed_session", lambda *a, **k: None)
    monkeypatch.setattr(terminal, "_build_transport_command", lambda cfg: ("ssh", ["bash", "--noprofile", "--norc"]))


TROUBLES = ["corrupt", "state_dir_unwritable", "save_failed", "lock_held", "finalizing", "recovery_required",
            "roots_unset", "roots_invalid"]


@pytest.mark.parametrize("trouble", TROUBLES)
def test_terminal_operations_unaffected_by_recording_trouble(env, monkeypatch, trouble):
    _patch_open(monkeypatch)
    s = rs.open_local_session("R1")
    holder = None
    rec("R1", action="start", path=str(env / "t.txt"))
    path = recording._paths("R1")[0]
    if trouble == "corrupt":
        path.write_text("garbage")
    elif trouble == "state_dir_unwritable":
        os.chmod(recording.STATE_ROOT, 0o500)
    elif trouble == "save_failed":
        (env / "t.txt").write_text("taken")
        assert rec("R1", action="stop")["state"] == "FAILED"
    elif trouble == "lock_held":
        holder = child("R1", None, hold=25.0, wait=False)
        assert holder.stdout.readline().strip() == "LOCKED"
    elif trouble == "finalizing":
        data = state("R1")
        data.update(state="FINALIZING", stop_requested_offset=data["start_offset"])
        path.write_text(json.dumps(data))
    elif trouble == "recovery_required":
        data = state("R1")
        data.update(state="FAILED", retryable=False, error_code="RECOVERY_REQUIRED", error_reason="x",
                    end_offset=data["start_offset"])
        path.write_text(json.dumps(data))
    elif trouble == "roots_unset":
        monkeypatch.delenv(recording.ROOTS_ENV)
    elif trouble == "roots_invalid":
        monkeypatch.setenv(recording.ROOTS_ENV, "relative/nonsense")
    try:
        timings = {}

        def timed(name, fn):
            t0 = time.monotonic()
            result = fn()
            timings[name] = time.monotonic() - t0
            return result

        assert timed("send", lambda: terminal.send_to_device("R1", "echo STILL-OK", None, True))["device"] == "R1"
        assert "content" in timed("read", lambda: mcp_server.terminal_read("R1", 20))
        assert timed("list", terminal.list_device_sessions)[0]["device"] == "R1"
        assert timed("monitor", lambda: terminal.capture_device_terminal_view("R1", 20)) is not None
        assert timed("open_reuse", lambda: terminal.open_device_terminal("R1", {"transport": "ssh"}))["reused"] is True
        assert max(timings.values()) < 2.0, timings  # nothing waits for the Recording lock
        # a dead connection is re-created despite the trouble
        terminal.send_to_device("R1", "exit", None, True)
        assert rs.wait_until(lambda: terminal._pane_state(s) == "exited")
        old_log = terminal._pane_option(s, "@nlm_log_path")
        t0 = time.monotonic()
        assert terminal.open_device_terminal("R1", {"transport": "ssh"})["reused"] is False
        assert time.monotonic() - t0 < 4.0
        assert terminal._pane_option(s, "@nlm_log_path") != old_log and os.path.exists(old_log)
        t0 = time.monotonic()
        assert terminal.close_device_terminal("R1")["closed"] is True
        assert time.monotonic() - t0 < 4.0
        assert os.path.exists(old_log)
    finally:
        if holder is not None:
            holder.kill()
            holder.wait()
        os.chmod(recording.STATE_ROOT, 0o700)

# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording vs. terminal lifecycle: close/re-creation are never
refused or blocked by Recording; session-existence classification; locks;
log-deletion protection."""

from __future__ import annotations

import json
import os
import subprocess
import threading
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
    real_run = terminal._run
    real_socket = terminal.TMUX_SOCKET_NAME
    yield work
    # a test may have faked terminal._run or pointed the socket elsewhere: restore both
    # before cleaning up real sessions (monkeypatch itself is only undone after this teardown)
    terminal._run = real_run
    terminal.TMUX_SOCKET_NAME = real_socket
    rs.cleanup_sessions()
    # (a raw helper session carries no ownership tag, so list-by-ownership would skip it)
    terminal._run_unguarded(["kill-session", "-t", "keepalive-x"], check=False)


def rec(device, **kw):
    return mcp_server.terminal_read(device, recording=kw)


def keepalive():
    """A second tmux session so the server outlives the device session."""
    terminal._ensure_tmux_environment()
    terminal._run(["new-session", "-d", "-s", "keepalive-x", "cat"], check=False)


def state(device):
    return json.loads(recording._paths(device)[0].read_text())


def patch_open_for_local_bash(monkeypatch):
    monkeypatch.setattr(terminal, "_ensure_host_keys", lambda *a, **k: None)
    monkeypatch.setattr(terminal, "_authenticate_managed_session", lambda *a, **k: None)
    monkeypatch.setattr(terminal, "_enable_for_new_managed_session", lambda *a, **k: None)
    monkeypatch.setattr(terminal, "_build_transport_command", lambda cfg: ("ssh", ["bash", "--noprofile", "--norc"]))


# ---------------------------------------------------------------- close


def test_close_records_confirmed_evidence_and_stop_finalizes_partial(env):
    s = rs.open_local_session("R1")
    dest = env / "c.txt"
    rec("R1", action="start", path=str(dest))
    rs.run_cmd("R1", s, "echo BEFORE-CLOSE", "C1")
    closed = terminal.close_device_terminal("R1")
    assert set(closed) == {"device", "session_name", "closed"} and closed["closed"] is True
    status = rec("R1", action="status")
    assert status["state"] == "RECORDING"
    term = status["session_termination"]
    assert term["reason"] == "terminal_close" and term["confirmed"] is True
    assert rec("R1", action="start", path=str(env / "n.txt"))["error_code"] == "RECORDING_ALREADY_ACTIVE"
    done = rec("R1", action="stop")
    assert done["state"] == "PARTIAL" and done["finalization_reason"] == "terminal_close"
    assert "BEFORE-CLOSE" in dest.read_text()
    assert {"code": "SESSION_ENDED_BEFORE_STOP"} in done["warnings"]
    assert rec("R1", action="stop") == done


def test_close_is_never_blocked_by_recording_trouble(env, monkeypatch):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "c.txt"))
    # lock held by someone else -> bounded wait, then the close still happens
    other = recording.RecordingLock("R1", 0).acquire()
    started = time.monotonic()
    closed = terminal.close_device_terminal("R1")
    elapsed = time.monotonic() - started
    other.release()
    assert closed["closed"] is True and 0.4 <= elapsed < 3.0, elapsed
    print("NLM_CLOSE_LOCK_WAIT_SECONDS", round(elapsed, 3))
    assert state("R1")["session_termination"] is None  # no evidence could be written


@pytest.mark.parametrize("trouble", ["corrupt", "unwritable", "persist_fails", "recovery_required", "finalizing"])
def test_close_and_recreate_proceed_despite_recording_failures(env, monkeypatch, trouble):
    patch_open_for_local_bash(monkeypatch)
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "t.txt"))
    path = recording._paths("R1")[0]
    if trouble == "corrupt":
        path.write_text("garbage")
    elif trouble == "unwritable":
        os.chmod(recording.STATE_ROOT, 0o500)
    elif trouble == "persist_fails":
        monkeypatch.setattr(recording, "_persist", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    elif trouble == "recovery_required":
        data = state("R1")
        data.update(state="FAILED", retryable=False, error_code="RECOVERY_REQUIRED", error_reason="x", end_offset=data["start_offset"])
        path.write_text(json.dumps(data))
    elif trouble == "finalizing":
        data = state("R1")
        data.update(state="FINALIZING", stop_requested_offset=data["start_offset"])
        path.write_text(json.dumps(data))
    try:
        old_log = rs.log_path("R1", s)
        old_size = os.path.getsize(old_log)
        terminal.send_to_device("R1", "exit", None, True)  # connection ends -> dead pane
        assert rs.wait_until(lambda: terminal._pane_state(s) == "exited")
        reopened = terminal.open_device_terminal("R1", {"transport": "ssh"})  # re-creation
        assert reopened["reused"] is False
        new_log = terminal._pane_option(s, "@nlm_log_path")
        assert new_log != old_log and os.path.exists(old_log)
        terminal.send_to_device("R1", "echo NEWSESSION", None, True)
        assert rs.wait_until(lambda: b"NEWSESSION" in open(new_log, "rb").read())
        assert b"NEWSESSION" not in open(old_log, "rb").read()  # new session never appends to the old log
        closed = terminal.close_device_terminal("R1")
        assert closed["closed"] is True and os.path.exists(new_log) and os.path.exists(old_log)
    finally:
        os.chmod(recording.STATE_ROOT, 0o700)


def test_recreation_records_session_recreated_and_old_recording_is_finalized_from_old_log(env, monkeypatch):
    patch_open_for_local_bash(monkeypatch)
    s = rs.open_local_session("R1")
    dest = env / "old.txt"
    rec("R1", action="start", path=str(dest))
    rs.run_cmd("R1", s, "echo OLD-SESSION-DATA", "O1")
    done_session_id = terminal._pane_option(s, "@nlm_session_id")
    terminal.send_to_device("R1", "exit", None, True)
    assert rs.wait_until(lambda: terminal._pane_state(s) == "exited")
    terminal.open_device_terminal("R1", {"transport": "ssh"})
    term = state("R1")["session_termination"]
    assert term["reason"] == "session_recreated" and term["confirmed"] is True
    s2 = s
    terminal.send_to_device("R1", "echo NEW-SESSION-DATA", None, True)
    new_log = terminal._pane_option(s2, "@nlm_log_path")
    assert rs.wait_until(lambda: b"NEW-SESSION-DATA" in open(new_log, "rb").read())
    done = rec("R1", action="stop")
    assert done["state"] == "PARTIAL" and done["finalization_reason"] == "session_recreated"
    text = dest.read_text()
    assert "OLD-SESSION-DATA" in text and "NEW-SESSION-DATA" not in text
    # the old unit's auth is not inherited: the new unit has its own id and its own confirmation
    new_id = terminal._pane_option(s2, "@nlm_session_id")
    assert new_id != done_session_id and terminal._pane_option(s2, "@nlm_auth") == new_id
    again = rec("R1", action="start", path=str(env / "again.txt"))
    assert again["state"] == "RECORDING" and again["recording_id"] != done["recording_id"]
    assert state("R1")["session_identity"] == new_id and state("R1")["source_log_path"] == new_log


def test_open_reusing_a_live_session_takes_no_recording_lock(env, monkeypatch):
    patch_open_for_local_bash(monkeypatch)
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "t.txt"))
    holder = recording.RecordingLock("R1", 0).acquire()
    started = time.monotonic()
    result = terminal.open_device_terminal("R1", {"transport": "ssh"})
    holder.release()
    assert result["reused"] is True and time.monotonic() - started < 0.4
    assert state("R1")["session_termination"] is None


def test_recreation_double_check_prefers_reuse(env, monkeypatch):
    patch_open_for_local_bash(monkeypatch)
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "t.txt"))
    old_id = terminal._pane_option(s, "@nlm_session_id")
    # while the guard waits for the Recording lock the pane is judged live again
    calls = {"n": 0}
    real = terminal._pane_state

    def flaky(name):
        calls["n"] += 1
        return "exited" if calls["n"] == 1 else real(name)

    monkeypatch.setattr(terminal, "_pane_state", flaky)
    result = terminal.open_device_terminal("R1", {"transport": "ssh"})
    assert result["reused"] is True and terminal._pane_option(s, "@nlm_session_id") == old_id
    assert state("R1")["session_termination"] is None


# ----------------------------------------------------- classification


def make_state(env):
    s = rs.open_local_session("R1")
    started = rec("R1", action="start", path=str(env / "k.txt"))
    assert started["state"] == "RECORDING", started
    return s, state("R1")


def test_classify_live_session_is_A(env):
    s, st = make_state(env)
    assert recording.classify_session(st) == ("A", "explicit_stop")


def test_classify_absent_session_on_live_server_is_B(env):
    s, st = make_state(env)
    keepalive()
    terminal._run(["kill-session", "-t", s])
    assert recording.classify_session(st) == ("B", "tmux_session_lost")


def test_classify_dead_pane_is_B_session_ended(env):
    s, st = make_state(env)
    terminal.send_to_device("R1", "exit", None, True)
    assert rs.wait_until(lambda: terminal._pane_state(s) == "exited")
    assert recording.classify_session(st) == ("B", "session_ended")


def test_classify_same_name_new_creation_unit_is_C(env):
    s, st = make_state(env)
    keepalive()
    terminal._run(["kill-session", "-t", s])
    rs.open_local_session("R1")
    assert recording.classify_session(st) == ("C", "session_identity_mismatch")


def fake_down(monkeypatch, stderr="error connecting to /x (No such file or directory)"):
    class R:
        returncode, stdout = 1, ""

    r = R()
    r.stderr = stderr
    monkeypatch.setattr(terminal, "_run", lambda args, check=True: r if args[0] == "list-sessions" else subprocess.run(["true"], capture_output=True, text=True))


def test_unreachable_server_with_live_pid_is_D_not_session_loss(env, monkeypatch):
    s, st = make_state(env)
    st["tmux_server_identity"]["pid"] = os.getpid()  # a process that certainly exists
    fake_down(monkeypatch)
    assert recording.classify_session(st)[0] == "D"


def test_server_pid_not_running_is_B(env, monkeypatch):
    s, st = make_state(env)
    dead = subprocess.Popen(["true"])
    dead.wait()
    st["tmux_server_identity"]["pid"] = dead.pid
    fake_down(monkeypatch)
    assert recording.classify_session(st) == ("B", "tmux_session_lost")


def test_identity_mismatch_with_live_recorded_pid_is_E(env):
    s, st = make_state(env)
    st["tmux_server_identity"]["start_time"] = "1"
    st["tmux_server_identity"]["pid"] = os.getpid()
    assert recording.classify_session(st)[0] == "E"


def test_other_socket_is_not_session_loss(env, monkeypatch):
    s, st = make_state(env)
    st["tmux_server_identity"]["pid"] = os.getpid()
    monkeypatch.setattr(terminal, "TMUX_SOCKET_NAME", "some-other-socket")
    assert recording.classify_session(st)[0] in ("D", "E")


def test_unknown_failure_is_F(env, monkeypatch):
    s, st = make_state(env)
    st["tmux_server_identity"]["pid"] = None
    fake_down(monkeypatch, stderr="protocol version mismatch")
    assert recording.classify_session(st)[0] == "F"


def test_confirmed_evidence_is_G_even_when_tmux_is_unreachable_but_intent_alone_is_not(env, monkeypatch):
    s, st = make_state(env)
    st["tmux_server_identity"]["pid"] = os.getpid()
    st["session_termination"] = {
        "reason": "terminal_close", "session_identity": st["session_identity"],
        "tmux_server_identity": st["tmux_server_identity"], "intent_at": "x", "confirmed": False, "confirmed_at": None,
    }
    fake_down(monkeypatch)
    assert recording.classify_session(st)[0] == "D"  # intent is not evidence
    st["session_termination"]["confirmed"] = True
    assert recording.classify_session(st) == ("G", "terminal_close")
    st["session_termination"]["session_identity"] = "someone-else"
    assert recording.classify_session(st)[0] == "D"


@pytest.mark.parametrize("cls", ["D", "E", "F"])
def test_stop_with_unknown_existence_is_boundary_unverified_and_changes_nothing(env, monkeypatch, cls):
    s = rs.open_local_session("R1")
    dest = env / "u.txt"
    rec("R1", action="start", path=str(dest))
    before = recording._paths("R1")[0].read_bytes()
    real = recording.classify_session
    monkeypatch.setattr(recording, "classify_session", lambda st: (cls, None))
    result = rec("R1", action="stop")
    assert result["error_code"] == "BOUNDARY_UNVERIFIED" and result["state"] == "RECORDING"
    assert recording._paths("R1")[0].read_bytes() == before and not dest.exists()
    monkeypatch.setattr(recording, "classify_session", real)
    # the session was in fact alive: a later stop is a normal COMPLETED, never a wrongly confirmed PARTIAL
    assert rec("R1", action="stop")["state"] == "COMPLETED"


def test_session_gone_but_log_still_growing_is_unverified(env, monkeypatch):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "g.txt"))
    monkeypatch.setattr(recording, "classify_session", lambda st: ("B", "session_ended"))
    monkeypatch.setattr(recording, "wait_stable", lambda fd: ("timeout", 1))
    result = rec("R1", action="stop")
    assert result["error_code"] == "BOUNDARY_UNVERIFIED" and result["state"] == "RECORDING"
    monkeypatch.setattr(recording, "wait_stable", lambda fd: ("stable", os.fstat(fd).st_size))
    assert rec("R1", action="stop")["state"] == "PARTIAL"  # residual flush settled


def test_last_session_closed_server_exits_then_stop_is_partial(env):
    s = rs.open_local_session("R1")
    dest = env / "last.txt"
    rec("R1", action="start", path=str(dest))
    rs.run_cmd("R1", s, "echo LASTDATA", "LD")
    terminal._run(["kill-session", "-t", s])  # not through terminal_close: no evidence at all
    assert rs.wait_until(lambda: recording._server_rows()[0] != "ok", timeout=5)
    done = rec("R1", action="stop")
    assert done["state"] == "PARTIAL" and done["finalization_reason"] == "tmux_session_lost"
    assert "LASTDATA" in dest.read_text()


# ---------------------------------------------------------------- locks


def test_start_and_stop_are_nonblocking_across_processes(env):
    s = rs.open_local_session("R1")
    holder = child("R1", None, hold=4.0, wait=False)
    assert holder.stdout.readline().strip() == "LOCKED"
    try:
        t0 = time.monotonic()
        busy = rec("R1", action="start", path=str(env / "b.txt"))
        assert busy["error_code"] == "RECORDING_BUSY" and time.monotonic() - t0 < 0.5
        assert rec("R1", action="stop")["error_code"] == "RECORDING_BUSY"
        assert rec("R1", action="status")["state"] == "IDLE"  # status never locks
        assert not recording._paths("R1")[0].exists()
    finally:
        holder.kill()
        holder.wait()
    assert rec("R1", action="start", path=str(env / "b.txt"))["state"] == "RECORDING"  # lock freed by dead holder


def test_concurrent_starts_exactly_one_wins(env):
    s = rs.open_local_session("R1")
    results = []
    barrier = threading.Barrier(4)

    def go(i):
        barrier.wait()
        results.append(rec("R1", action="start", path=str(env / f"c{i}.txt"))["error_code"])

    threads = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(None) == 1, results
    assert all(r in ("RECORDING_BUSY", "RECORDING_ALREADY_ACTIVE") for r in results if r)


def test_different_devices_do_not_serialize(env):
    a, b = recording.RecordingLock("R1", 0).acquire(), recording.RecordingLock("R2", 0).acquire()
    assert a.held and b.held
    a.release()
    b.release()


def test_terminal_io_not_blocked_while_saving(env, monkeypatch):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "slow.raw"), format="raw")
    rs.run_cmd("R1", s, "seq 1 4000", "SL")
    monkeypatch.setattr(recording, "CHUNK", 1024)
    entered = threading.Event()

    def slow(name):
        if name == "chunk":
            entered.set()
            time.sleep(0.05)

    monkeypatch.setattr(recording, "_fault_point", slow)
    holder = {}
    t = threading.Thread(target=lambda: holder.update(r=rec("R1", action="stop")))
    t.start()
    assert entered.wait(10)
    t0 = time.monotonic()
    lock = terminal._session_lock(terminal.derive_production_session_name("R1"))
    assert lock.acquire(blocking=False)  # Terminal I/O lock is free during saving
    lock.release()
    terminal.send_to_device("R1", "echo IO-WORKS", None, True)
    assert "content" in mcp_server.terminal_read("R1", 5)
    assert recording.read_state("R1")["state"] == "FINALIZING"  # status needs no lock
    assert time.monotonic() - t0 < 1.0
    t.join(60)
    assert holder["r"]["state"] == "COMPLETED"


# ------------------------------------------------------ log deletion


def test_log_deletion_protection(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "d.txt"))
    terminal.close_device_terminal("R1")
    with pytest.raises(terminal.TerminalError, match="recording needs it"):
        terminal.build_device_all_deletion_plan("R1")
    with pytest.raises(terminal.TerminalError):
        terminal.build_global_all_deletion_plan()
    logs = list((terminal.LOGS_ROOT / "R1").iterdir())
    assert len(logs) == 1 and logs[0].exists()
    # COMPLETED/PARTIAL logs follow the existing policy
    assert rec("R1", action="stop")["state"] == "PARTIAL"
    plan = terminal.build_device_all_deletion_plan("R1")
    terminal.apply_deletion_plan(plan)
    assert not logs[0].exists()


def test_log_deletion_refused_when_recording_lock_busy(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "d.txt"))
    rec("R1", action="stop")
    terminal.close_device_terminal("R1")
    plan = terminal.build_device_all_deletion_plan("R1")
    holder = child("R1", None, hold=4.0, wait=False)
    assert holder.stdout.readline().strip() == "LOCKED"
    try:
        with pytest.raises(terminal.TerminalError, match="RECORDING_BUSY"):
            terminal.apply_deletion_plan(plan)
        assert all(p.exists() for p in plan.files)
    finally:
        holder.kill()
        holder.wait()
    terminal.apply_deletion_plan(plan)
    assert not any(p.exists() for p in plan.files)


def test_failed_retryable_and_recovery_required_protect_the_log(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "d.txt"))
    (env / "d.txt").write_text("x")
    assert rec("R1", action="stop")["retryable"] is True
    terminal.close_device_terminal("R1")
    with pytest.raises(terminal.TerminalError):
        terminal.build_device_all_deletion_plan("R1")
    assert rec("R1", action="stop", path=str(env / "e.txt"))["state"] == "COMPLETED"
    terminal.build_device_all_deletion_plan("R1")

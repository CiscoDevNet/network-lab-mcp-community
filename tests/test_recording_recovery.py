# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording: crashes, retries and recovery, with real separate
processes dying at named fault points."""

from __future__ import annotations

import json
import os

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
    monkeypatch.setattr(lab, "verify_device_in_active_topology", lambda d: None if d in ("R1", "R2") else (_ for _ in ()).throw(lab.LabConfigError("no")))
    yield work
    rs.cleanup_sessions()


def rec(device, **kw):
    return mcp_server.terminal_read(device, recording=kw)


def state_file(device):
    return json.loads(recording._paths(device)[0].read_text())


def test_stop_acceptance_survives_crash_and_never_widens(env):
    """Design 13.6: crash after stop acceptance, before end_offset."""
    s = rs.open_local_session("R1")
    dest = env / "r1.raw"
    started = rec("R1", action="start", path=str(dest), format="raw")
    rs.run_cmd("R1", s, "echo OUTPUT-A", "EA")
    code, _, _ = child("R1", {"action": "stop"}, crash="stop_accepted")
    assert code == 77
    persisted = state_file("R1")
    assert persisted["state"] == "FINALIZING" and persisted["end_offset"] is None
    stop_req = persisted["stop_requested_offset"]
    assert stop_req >= started["start_offset"] and persisted["stop_requested_at"]
    # the session continues; unrelated output B arrives after the crash
    rs.run_cmd("R1", s, "echo OUTPUT-B", "EB")
    log = rs.log_bytes("R1", s)
    assert len(log) > stop_req and b"OUTPUT-B" in log[stop_req:]
    # status during FINALIZING needs no lock; start points at stop
    assert rec("R1", action="status")["state"] == "FINALIZING"
    assert rec("R1", action="start", path=str(env / "n.txt"))["error_code"] == "FINALIZATION_PENDING"
    assert rec("R1", action="stop", path=str(env / "other.txt"))["error_code"] == "PATH_CHANGE_NOT_ALLOWED"
    done = rec("R1", action="stop")
    assert done["state"] == "PARTIAL"
    assert done["end_offset"] == stop_req and done["stop_requested_offset"] == stop_req
    data = dest.read_bytes()
    assert data == log[started["start_offset"]:stop_req]
    assert b"OUTPUT-A" in data and b"OUTPUT-B" not in data
    assert done["synchronization_status"]["stop"] == "unverified"
    assert done["finalization_reason"] == "stop_interrupted_before_end_offset"
    assert {"code": "STOP_INTERRUPTED_BEFORE_END_OFFSET"} in done["warnings"]
    assert done["ended_at"] == done["stop_requested_at"]
    print("NLM_STOP_BOUNDARY", started["start_offset"], stop_req, len(log), done["end_offset"], len(data))


def test_crash_before_stop_is_accepted_leaves_recording(env, monkeypatch):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "a.txt"))
    real = recording._persist

    def failing(device, st, tag):
        raise recording.RecordingError("STATE_WRITE_FAILED", "disk")

    monkeypatch.setattr(recording, "_persist", failing)
    result = rec("R1", action="stop")
    assert result["error_code"] == "STATE_WRITE_FAILED" and result["state"] == "RECORDING"
    monkeypatch.setattr(recording, "_persist", real)
    assert state_file("R1")["state"] == "RECORDING" and state_file("R1")["stop_requested_offset"] is None
    assert rec("R1", action="stop")["state"] == "COMPLETED"


def test_crash_after_end_offset_keeps_end_and_intended_state(env):
    s = rs.open_local_session("R1")
    dest = env / "e.raw"
    rec("R1", action="start", path=str(dest), format="raw")
    rs.run_cmd("R1", s, "echo FIRST", "F1")
    code, _, _ = child("R1", {"action": "stop"}, crash="end_offset_persisted")
    assert code == 77
    persisted = state_file("R1")
    end = persisted["end_offset"]
    assert end is not None and persisted["intended_final_state"] == "COMPLETED"
    rs.run_cmd("R1", s, "echo LATER", "F2")
    done = rec("R1", action="stop")
    assert done["state"] == "COMPLETED" and done["end_offset"] == end  # storage-only interruption stays COMPLETED
    assert done["finalization_reason"] == "explicit_stop"
    assert b"LATER" not in dest.read_bytes()
    assert done["ended_at"] == persisted["ended_at"] and done["stop_requested_at"] == persisted["stop_requested_at"]


@pytest.mark.parametrize("point", ["tmp_planned", "tmp_created", "ready", "linked", "final"])
def test_crash_at_each_publish_phase_recovers_to_one_correct_file(env, point):
    s = rs.open_local_session("R1")
    dest = env / "p.raw"
    rec("R1", action="start", path=str(dest), format="raw")
    rs.run_cmd("R1", s, "seq 1 300", "PH")
    code, _, _ = child("R1", {"action": "stop"}, crash=point)
    assert code == 77
    done = rec("R1", action="stop")
    assert done["state"] == "COMPLETED", done
    log = rs.log_bytes("R1", s)
    assert dest.read_bytes() == log[done["start_offset"]:done["end_offset"]]
    assert [p.name for p in env.iterdir()] in (["p.raw"],) or all(
        p.name == "p.raw" or p.name.startswith(".network-lab-recording-") for p in env.iterdir()
    )
    leftovers = [p for p in env.iterdir() if p.name != "p.raw"]
    if point != "tmp_planned":
        assert leftovers == [], leftovers  # our own temp files are cleaned up by recovery
    assert dest.stat().st_mode & 0o777 == 0o600


def test_third_party_file_with_identical_content_is_not_ours(env):
    s = rs.open_local_session("R1")
    dest = env / "t.raw"
    rec("R1", action="start", path=str(dest), format="raw")
    rs.run_cmd("R1", s, "echo CONTENT", "T1")
    code, _, _ = child("R1", {"action": "stop"}, crash="ready")
    assert code == 77
    tmp = [p for p in env.iterdir() if p.name.startswith(".network-lab-recording-")][0]
    dest.write_bytes(tmp.read_bytes())  # a third party creates an identical file
    before = dest.stat().st_ino
    result = rec("R1", action="stop")
    assert result["state"] == "FAILED" and result["error_code"] == "RECOVERY_REQUIRED" and result["retryable"] is False
    assert dest.stat().st_ino == before and dest.read_bytes() == tmp.read_bytes()
    # no automatic republish, no abandonment, no new recording
    assert rec("R1", action="stop")["error_code"] == "RECOVERY_REQUIRED"
    assert rec("R1", action="start", path=str(env / "z.txt"), acknowledge_failed=True)["error_code"] == "RECOVERY_REQUIRED"
    assert rec("R1", action="start", path=str(env / "z.txt"))["error_code"] == "RECOVERY_REQUIRED"
    assert not (env / "z.txt").exists()
    assert tmp.exists()  # unowned/unclear temp is never deleted


def test_retry_with_new_path_keeps_offsets_and_excludes_new_output(env):
    s = rs.open_local_session("R1")
    dest = env / "d.txt"
    rec("R1", action="start", path=str(dest))
    rs.run_cmd("R1", s, "echo KEEP-ME", "R1M")
    dest.write_text("someone else's file")  # appears after start validation
    failed = rec("R1", action="stop")
    assert failed["state"] == "FAILED" and failed["error_code"] == "DESTINATION_EXISTS" and failed["retryable"] is True
    assert dest.read_text() == "someone else's file"
    assert rec("R1", action="start", path=str(env / "n.txt"))["error_code"] == "UNRESOLVED_RECORDING"
    assert rec("R1", action="status")["state"] == "FAILED"
    rs.run_cmd("R1", s, "echo NOT-MINE", "R2M")
    second = rec("R1", action="stop", path=str(dest))  # same path still exists -> fails again
    assert second["state"] == "FAILED" and second["retryable"] is True
    done = rec("R1", action="stop", path=str(env / "retry.txt"))
    assert done["state"] == "COMPLETED" and done["path"] == str(env / "retry.txt")
    for key in ("start_offset", "stop_requested_offset", "end_offset", "started_at", "stop_requested_at", "ended_at"):
        assert done[key] == failed[key], key
    text = (env / "retry.txt").read_text()
    assert "KEEP-ME" in text and "NOT-MINE" not in text
    assert done["warnings"] == [w for i, w in enumerate(done["warnings"]) if w not in done["warnings"][:i]]
    assert dest.read_text() == "someone else's file"


def test_stop_without_a_usable_root_is_refused_and_changes_nothing(env, monkeypatch):
    # Intentional spec change (zero-configuration roots): a stop this process may not write is refused
    # before anything is persisted; it no longer turns the recording into FAILED.
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "q.txt"))
    before = state_file("R1")
    monkeypatch.delenv(recording.ROOTS_ENV)  # the test process started in the repository: not a usable default root
    refused = rec("R1", action="stop")
    assert refused["error_code"] == "RECORDING_ROOTS_NOT_CONFIGURED" and refused["state"] == "RECORDING"
    assert refused["root_status"] == "invalid" and refused["root_reason"] == "protected_path"
    assert state_file("R1") == before and before["stop_requested_offset"] is None
    monkeypatch.setenv(recording.ROOTS_ENV, str(env))
    done = rec("R1", action="stop")
    assert done["state"] == "COMPLETED" and done["start_offset"] == before["start_offset"]


def test_unrecoverable_failure_needs_acknowledgement(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "u.txt"))
    os.unlink(rs.log_path("R1", s))
    failed = rec("R1", action="stop")
    assert failed["state"] == "FAILED" and failed["error_code"] == "SOURCE_LOG_MISSING" and failed["retryable"] is False
    assert rec("R1", action="stop")["error_code"] == "SOURCE_LOG_MISSING"
    # acknowledge_failed outside its one valid state is refused, even when false
    assert rec("R1", action="start", path=str(env / "v.txt"))["error_code"] == "ACKNOWLEDGEMENT_REQUIRED"
    assert rec("R1", action="start", path=str(env / "v.txt"), acknowledge_failed=False)["error_code"] == "ACKNOWLEDGEMENT_REQUIRED"
    terminal.close_device_terminal("R1")
    s = rs.open_local_session("R1")
    new = rec("R1", action="start", path=str(env / "v.txt"), acknowledge_failed=True)
    assert new["state"] == "RECORDING" and new["recording_id"] != failed["recording_id"]
    assert state_file("R1")["previous_failure"]["error_code"] == "SOURCE_LOG_MISSING"
    assert rec("R1", action="start", path=str(env / "w.txt"), acknowledge_failed=True)["error_code"] == "ACKNOWLEDGEMENT_NOT_APPLICABLE"


@pytest.mark.parametrize("mutation,code", [("replace", "SOURCE_LOG_REPLACED"), ("truncate", "SOURCE_LOG_TRUNCATED")])
def test_log_replacement_and_truncation_detected(env, mutation, code):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "m.txt"))
    rs.run_cmd("R1", s, "seq 1 200", "MU")
    path = rs.log_path("R1", s)
    if mutation == "replace":
        os.unlink(path)
        open(path, "wb").write(b"fake")
    else:
        os.truncate(path, 3)
    result = rec("R1", action="stop")
    assert result["state"] == "FAILED" and result["error_code"] == code and result["retryable"] is False
    assert not (env / "m.txt").exists()


def test_symlinked_log_is_rejected(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "l.txt"))
    path = rs.log_path("R1", s)
    real = path + ".real"
    os.rename(path, real)
    os.symlink(real, path)
    assert rec("R1", action="stop")["error_code"] == "SOURCE_LOG_REPLACED"


def test_state_corruption_is_never_idle_and_never_overwritten(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "c.txt"))
    path = recording._paths("R1")[0]
    path.write_text("{ not json")
    for action in ({"action": "status"}, {"action": "stop"}, {"action": "start", "path": str(env / "d.txt")}):
        result = rec("R1", **action)
        assert result["error_code"] == "STATE_CORRUPTED" and result["state"] is None
    assert path.read_text() == "{ not json"
    # the terminal itself is unaffected, and logs of that device are protected
    assert terminal.send_to_device("R1", "echo ok", None, True)["device"] == "R1"
    terminal.close_device_terminal("R1")
    with pytest.raises(terminal.TerminalError, match="STATE_CORRUPTED"):
        terminal.build_device_all_deletion_plan("R1")


def test_finalizing_without_stop_requested_offset_is_corrupt(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "c.txt"))
    data = state_file("R1")
    data["state"] = "FINALIZING"
    recording._paths("R1")[0].write_text(json.dumps(data))
    assert rec("R1", action="status")["error_code"] == "STATE_CORRUPTED"
    assert rec("R1", action="stop")["error_code"] == "STATE_CORRUPTED"


def test_state_with_wrong_device_or_unmanaged_log_is_rejected(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "c.txt"))
    data = state_file("R1")
    recording._paths("R2")[0].write_text(json.dumps(data))  # R1's state under R2's name
    assert rec("R2", action="status")["error_code"] == "STATE_CORRUPTED"
    data["source_log_path"] = "/etc/passwd"
    data["device"] = "R2"
    recording._paths("R2")[0].write_text(json.dumps(data))
    assert rec("R2", action="status")["error_code"] == "STATE_CORRUPTED"


def test_outside_topology_status_and_stop_only_for_valid_existing_state(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "o.txt"))
    data = state_file("R1")
    # device "R9" is not in the active topology and has no state file
    assert rec("R9", action="status")["error_code"] == "DEVICE_NOT_FOUND"
    assert rec("R9", action="stop")["error_code"] == "DEVICE_NOT_FOUND"
    with pytest.raises(Exception):
        rec("R9", action="start", path=str(env / "o2.txt"))
    # R1 leaves the active topology: its recording is still inspectable and stoppable
    monkey_allowed = lab.verify_device_in_active_topology
    lab.verify_device_in_active_topology = lambda d: (_ for _ in ()).throw(lab.LabConfigError("gone"))
    try:
        assert rec("R1", action="status")["state"] == "RECORDING"
        assert rec("R1", action="stop")["state"] == "COMPLETED"
        with pytest.raises(Exception):
            rec("R1", action="start", path=str(env / "o3.txt"))
    finally:
        lab.verify_device_in_active_topology = monkey_allowed
    for bad in ("../R1", "R1/..", "r1 ", ""):
        with pytest.raises(Exception):
            mcp_server.terminal_read(bad, recording={"action": "status"})


def test_new_process_sees_state_after_mcp_restart(env):
    s = rs.open_local_session("R1")
    started = rec("R1", action="start", path=str(env / "restart.txt"))
    code, status, _ = child("R1", {"action": "status"})
    assert code == 0 and status["state"] == "RECORDING" and status["recording_id"] == started["recording_id"]
    rs.run_cmd("R1", s, "echo AFTER-RESTART", "RS")
    code, done, _ = child("R1", {"action": "stop"})
    assert done["state"] == "COMPLETED" and "AFTER-RESTART" in (env / "restart.txt").read_text()

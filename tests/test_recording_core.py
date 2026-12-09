# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording: basic flows against a real isolated tmux session."""

from __future__ import annotations

import hashlib
import os
import stat

import pytest

from network_lab_mcp import lab, mcp_server, recording, terminal
from tests import recording_support as rs


@pytest.fixture()
def env(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv(recording.ROOTS_ENV, str(work))
    rs.fast_sync(monkeypatch)
    allowed = {"R1", "R2"}

    def verify(device):
        if device not in allowed:
            raise lab.LabConfigError("not in active topology")

    monkeypatch.setattr(lab, "verify_device_in_active_topology", verify)
    yield work
    rs.cleanup_sessions()


def rec(device, **kw):
    return mcp_server.terminal_read(device, recording=kw)


def test_tool_count_and_schema_unchanged():
    import asyncio

    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert sorted(t.name for t in tools) == sorted(
        ["get_active_topology", "get_execution_instructions", "terminal_open", "terminal_send", "terminal_read",
         "terminal_list", "terminal_close"]
    )
    props = {t.name: set(t.input_schema["properties"]) for t in tools}
    assert props["terminal_read"] == {"device", "lines", "recording"}
    assert props["terminal_send"] == {"device", "text", "keys", "enter"}
    assert props["terminal_open"] == {"device"}
    assert props["terminal_close"] == {"device"}


def test_plain_read_unchanged(env):
    s = rs.open_local_session("R1")
    out = mcp_server.terminal_read("R1", 5)
    assert set(out) == {"device", "session_name", "content"}


def test_raw_recording_is_exact_byte_span_and_hash(env):
    s = rs.open_local_session("R1")
    dest = env / "r1.raw"
    started = rec("R1", action="start", path=str(dest), format="raw")
    assert started["state"] == "RECORDING" and started["error_code"] is None
    start = started["start_offset"]
    rs.run_cmd("R1", s, "seq 1 1500", "DONE1")
    done = rec("R1", action="stop")
    assert done["state"] == "COMPLETED", done
    data = dest.read_bytes()
    log = rs.log_bytes("R1", s)
    assert data == log[done["start_offset"]:done["end_offset"]]
    assert start == done["start_offset"] and done["stop_requested_offset"] <= done["end_offset"]
    assert b"1500" in data and b"DONE1" in data
    assert done["sha256"] == hashlib.sha256(data).hexdigest()
    assert done["saved_bytes"] == done["source_bytes"] == len(data)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert done["synchronization_status"] == {"start": "stable", "stop": "stable"}
    # idempotent stop returns the same result without rewriting
    again = rec("R1", action="stop")
    assert again == done and dest.read_bytes() == data
    assert rec("R1", action="status") == done


def test_text_recording_large_exceeds_tmux_history(env):
    s = rs.open_local_session("R1")
    dest = env / "big.txt"
    rec("R1", action="start", path=str(dest))
    terminal.send_to_device("R1", "seq 1 30000; echo BIGDONE", None, True)
    path = rs.log_path("R1", s)
    assert rs.wait_until(lambda: open(path, "rb").read().count(b"BIGDONE") >= 2, timeout=30)
    done = rec("R1", action="stop")
    assert done["state"] == "COMPLETED", done
    lines = dest.read_text().splitlines()
    nums = [int(x) for x in lines if x.isdigit()]
    assert nums == list(range(1, 30001))  # nothing lost although tmux keeps 20000 lines
    assert "\r" not in dest.read_text()
    assert done["saved_bytes"] == dest.stat().st_size


def test_multiple_commands_and_reads_do_not_matter(env):
    s = rs.open_local_session("R1")
    dest = env / "multi.txt"
    rec("R1", action="start", path=str(dest))
    rs.run_cmd("R1", s, "echo AAA-ONE", "M1")
    mcp_server.terminal_read("R1", 3)
    rs.run_cmd("R1", s, "echo BBB-TWO", "M2")
    done = rec("R1", action="stop")
    text = dest.read_text()
    assert "AAA-ONE" in text and "BBB-TWO" in text and done["state"] == "COMPLETED"


def test_output_before_start_and_after_stop_excluded(env):
    s = rs.open_local_session("R1")
    rs.run_cmd("R1", s, "echo BEFORE-MARK", "B1")
    dest = env / "x.txt"
    rec("R1", action="start", path=str(dest))
    rs.run_cmd("R1", s, "echo INSIDE-MARK", "B2")
    rec("R1", action="stop")
    rs.run_cmd("R1", s, "echo AFTER-MARK", "B3")
    text = dest.read_text()
    assert "INSIDE-MARK" in text and "AFTER-MARK" not in text
    assert "BEFORE-MARK" not in text.replace("echo BEFORE-MARK", "")


def test_empty_recording(env):
    s = rs.open_local_session("R1")
    dest = env / "empty.txt"
    rec("R1", action="start", path=str(dest))
    done = rec("R1", action="stop")
    assert done["state"] == "COMPLETED" and done["source_bytes"] == 0 == done["saved_bytes"]
    assert dest.read_bytes() == b""
    assert done["sha256"] == hashlib.sha256(b"").hexdigest()
    assert {"code": "EMPTY_RECORDING"} in done["warnings"]


def test_text_that_converts_to_nothing(env):
    s = rs.open_local_session("R1")
    dest = env / "ctl.txt"
    rec("R1", action="start", path=str(dest))
    terminal.send_to_device("R1", "printf '\\033[2J\\033]0;x\\007'", None, True)
    path = rs.log_path("R1", s)
    assert rs.wait_until(lambda: b"\x1b[2J" in open(path, "rb").read().split(b"printf")[-1])
    done = rec("R1", action="stop")
    assert done["source_bytes"] > 0


def test_double_start_and_stop_without_start(env):
    s = rs.open_local_session("R1")
    assert rec("R1", action="stop")["error_code"] == "RECORDING_NOT_STARTED"
    assert rec("R1", action="status")["state"] == "IDLE"
    first = rec("R1", action="start", path=str(env / "a.txt"))
    second = rec("R1", action="start", path=str(env / "b.txt"))
    assert second["error_code"] == "RECORDING_ALREADY_ACTIVE" and second["recording_id"] == first["recording_id"]
    assert rec("R1", action="status")["state"] == "RECORDING"


def test_argument_validation_is_tool_error(env):
    from mcp.server.mcpserver.exceptions import ToolError

    s = rs.open_local_session("R1")
    for bad in (
        {"action": "pause"}, {"action": "start"}, {"action": "start", "path": "/x", "format": "pdf"},
        {"action": "start", "path": "/x", "bogus": 1}, {"action": "status", "path": "/x"},
        {"action": "stop", "format": "raw"}, {"action": "stop", "acknowledge_failed": True},
        {"action": "start", "path": 5}, {"action": "start", "path": "/x", "acknowledge_failed": "yes"},
    ):
        with pytest.raises(ToolError):
            mcp_server.terminal_read("R1", recording=bad)
    with pytest.raises(ToolError):
        mcp_server.terminal_read("R1", recording="start")
    assert rec("R1", action="status")["state"] == "IDLE"


def test_start_requires_session_auth_and_topology(env):
    from mcp.server.mcpserver.exceptions import ToolError

    assert rec("R1", action="start", path=str(env / "a.txt"))["error_code"] == "SESSION_NOT_AVAILABLE"
    with pytest.raises(ToolError):
        rec("ZZ", action="start", path=str(env / "a.txt"))
    session = terminal.derive_production_session_name("R1")
    terminal._ensure_managed_session(session, ["bash", "--noprofile", "--norc"], log_device_name="R1")
    assert rs.wait_until(lambda: terminal._pane_option(session, "@nlm_gate") == "open")
    terminal.send_to_device("R1", "PS1='R1# '", None, True)
    assert rs.wait_until(lambda: "R1#" in terminal._capture_pane(session, 5))
    assert rec("R1", action="start", path=str(env / "a.txt"))["error_code"] == "AUTHENTICATION_NOT_CONFIRMED"
    terminal._mark_authenticated(session)
    assert rec("R1", action="start", path=str(env / "a.txt"))["state"] == "RECORDING"


def test_password_prompt_is_not_a_usable_prompt(env):
    session = rs.open_local_session("R1")
    terminal.send_to_device("R1", "read -p 'Password: ' x", None, True)
    assert rs.wait_until(lambda: "Password:" in terminal._capture_pane(session, 3))
    assert rec("R1", action="start", path=str(env / "a.txt"))["error_code"] == "AUTHENTICATION_NOT_CONFIRMED"


def test_legacy_session_without_mapping_is_refused_only_for_recording(env):
    session = rs.open_local_session("R1")
    # an older version's session: pane identity and logging, but no log mapping
    for opt in ("@nlm_session_id", "@nlm_auth", "@nlm_log_path"):
        terminal._run(["set-option", "-w", "-u", "-t", session, opt])
    result = rec("R1", action="start", path=str(env / "a.txt"))
    assert result["error_code"] == "LEGACY_SESSION_UNSUPPORTED"
    assert terminal.send_to_device("R1", "echo hi", None, True)["device"] == "R1"  # terminal itself unaffected
    assert mcp_server.terminal_read("R1")["device"] == "R1"
    assert rec("R1", action="status")["state"] == "IDLE"


def test_parallel_devices_are_independent(env):
    s1, s2 = rs.open_local_session("R1"), rs.open_local_session("R2")
    rec("R1", action="start", path=str(env / "r1.txt"))
    rec("R2", action="start", path=str(env / "r2.txt"))
    rs.run_cmd("R1", s1, "echo ONLY-R1", "P1")
    rs.run_cmd("R2", s2, "echo ONLY-R2", "P2")
    a, b = rec("R1", action="stop"), rec("R2", action="stop")
    assert a["state"] == b["state"] == "COMPLETED"
    t1, t2 = (env / "r1.txt").read_text(), (env / "r2.txt").read_text()
    assert "ONLY-R1" in t1 and "ONLY-R2" not in t1 and "ONLY-R2" in t2 and "ONLY-R1" not in t2


def test_logging_pipe_remains_attached(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "a.txt"))
    assert terminal._run(["display-message", "-p", "-t", s, "#{pane_pipe}"]).stdout.strip() == "1"
    rec("R1", action="stop")
    assert terminal._run(["display-message", "-p", "-t", s, "#{pane_pipe}"]).stdout.strip() == "1"
    before = len(rs.log_bytes("R1", s))
    rs.run_cmd("R1", s, "echo STILL-LOGGING", "L1")
    assert len(rs.log_bytes("R1", s)) > before


def test_continuous_output_times_out_but_records(env, monkeypatch):
    s = rs.open_local_session("R1")
    terminal.send_to_device("R1", "while true; do echo tick; sleep 0.02; done", None, True)
    path = rs.log_path("R1", s)
    assert rs.wait_until(lambda: b"tick" in open(path, "rb").read())
    started = rec("R1", action="start", path=str(env / "c.txt"))
    assert started["state"] == "RECORDING"
    assert started["synchronization_status"]["start"] == "timeout"
    done = rec("R1", action="stop")
    assert done["state"] == "COMPLETED"  # timeout alone never makes it PARTIAL/FAILED
    assert done["synchronization_status"]["stop"] == "timeout"
    codes = [w["code"] for w in done["warnings"]]
    assert codes.count("LOG_BOUNDARY_NOT_STABLE") == 2
    terminal.send_to_device("R1", None, ["C-c"], False)


def test_size_limit(env, monkeypatch):
    s = rs.open_local_session("R1")
    monkeypatch.setattr(recording, "MAX_BYTES", 200)
    rec("R1", action="start", path=str(env / "s.txt"))
    rs.run_cmd("R1", s, "seq 1 500", "S1")
    done = rec("R1", action="stop")
    assert done["state"] == "FAILED" and done["error_code"] == "SIZE_LIMIT_EXCEEDED" and done["retryable"] is False
    assert not (env / "s.txt").exists()
    assert not [p for p in env.iterdir()]  # no temp left behind
    assert recording.MAX_BYTES == 200  # patched; production constant checked elsewhere


def test_production_size_limit_constant():
    import importlib

    assert importlib.reload(recording).MAX_BYTES == 268435456

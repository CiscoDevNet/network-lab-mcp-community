# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Zero-configuration Terminal Recording through a real MCP stdio server
process started with a working directory that is NOT the repository and with
NETWORK_LAB_RECORDING_ROOTS unset. Real MCP protocol (the SDK client), the
registered console script for the protocol/diagnostic checks, and the same
entry point behind an isolation wrapper for the full start/stop flow (the
wrapper only redirects tmux/log/state locations and the topology check; it does
not touch the working directory or the root logic). No real device, no real
terminal session, and no AI client is involved."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from network_lab_mcp import execution_context
from network_lab_mcp import recording, terminal
from tests import recording_support as rs

_SCRIPT = Path(sys.executable).parent / "network-lab-mcp"

_WRAPPER = r"""
import json, sys
from pathlib import Path
from network_lab_mcp import lab, mcp_server, recording, terminal
cfg = json.loads(sys.argv[1])
terminal.TMUX_SOCKET_NAME = cfg["socket"]
terminal.LOGS_ROOT = Path(cfg["logs"])
recording.STATE_ROOT = Path(cfg["state"])
recording.POLL_INTERVAL, recording.STABLE_WINDOW, recording.MAX_WAIT = 0.02, 0.12, 1.5
lab.verify_device_in_active_topology = lambda device: None
mcp_server.main()
"""


def _env():
    env = {k: v for k, v in os.environ.items() if k != recording.ROOTS_ENV and k != "NETWORK_LAB_RECORDING_STARTUP"}
    return env


def _run(params: StdioServerParameters, work):
    async def go():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                return await work(session)

    return asyncio.run(asyncio.wait_for(go(), 90))


def _call(session, name, args):
    async def go():
        res = await session.call_tool(name, args)
        assert not res.is_error, res.content
        return res.structured_content.get("result", res.structured_content) if res.structured_content else json.loads(res.content[0].text)

    return go()


@pytest.fixture()
def workspace(tmp_path):
    ws = tmp_path / "client-workspace"
    (ws / "investigation" / "snapshots").mkdir(parents=True)
    return ws


def test_registered_script_exposes_seven_tools_and_reports_the_startup_directory(workspace):
    assert _SCRIPT.exists() and workspace != execution_context.current_context().program_root
    params = StdioServerParameters(command=str(_SCRIPT), args=[], env=_env(), cwd=str(workspace))

    async def work(session):
        tools = [t.name for t in (await session.list_tools()).tools]
        # an unknown device with no recording: only read-only diagnostics, no tmux, no session, no lab write
        result = await _call(session, "terminal_read", {"device": "ZZ-NO-SUCH-DEVICE", "recording": {"action": "status"}})
        return tools, result

    tools, result = _run(params, work)
    assert sorted(tools) == sorted(
        ["get_active_topology", "get_execution_instructions", "terminal_open", "terminal_send", "terminal_read",
         "terminal_list", "terminal_close"]
    )
    assert result["root_source"] == "startup_cwd" and result["root_status"] == "valid"
    assert result["allowed_roots"] == [os.path.realpath(workspace)] and result["root_reason"] is None


def test_registered_script_started_in_the_repository_reports_the_protected_reason():
    params = StdioServerParameters(command=str(_SCRIPT), args=[], env=_env(), cwd=str(execution_context.current_context().program_root))

    async def work(session):
        return await _call(session, "terminal_read", {"device": "ZZ-NO-SUCH-DEVICE", "recording": {"action": "status"}})

    result = _run(params, work)
    assert (result["root_source"], result["root_status"], result["root_reason"], result["allowed_roots"]) == (
        "startup_cwd", "invalid", "protected_path", [],
    )


@pytest.mark.parametrize("value,reason", [("", "empty_explicit_setting"), ("relative", "invalid_explicit_setting")])
def test_registered_script_explicit_invalid_setting_has_no_fallback(workspace, value, reason):
    env = _env()
    env[recording.ROOTS_ENV] = value
    params = StdioServerParameters(command=str(_SCRIPT), args=[], env=env, cwd=str(workspace))

    async def work(session):
        return await _call(session, "terminal_read", {"device": "ZZ-NO-SUCH-DEVICE", "recording": {"action": "status"}})

    result = _run(params, work)
    assert (result["root_source"], result["root_status"], result["root_reason"], result["allowed_roots"]) == (
        "explicit_env", "invalid", reason, [],
    )


def test_startup_directory_is_not_exported_to_the_environment_or_children(workspace):
    code = (
        "import os; before=dict(os.environ); import network_lab_mcp.mcp_server, network_lab_mcp.recording; "
        "print(sorted(set(os.environ)-set(before)), os.environ==before)"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(workspace), env=_env(), capture_output=True, text=True)
    assert out.stdout.strip() == "[] True", (out.stdout, out.stderr)


def test_full_flow_from_a_workspace_outside_the_repository(workspace, tmp_path):
    session_name = rs.open_local_session("R1")
    try:
        cfg = {"socket": terminal.TMUX_SOCKET_NAME, "logs": str(terminal.LOGS_ROOT), "state": str(recording.STATE_ROOT)}
        params = StdioServerParameters(
            command=sys.executable, args=["-c", _WRAPPER, json.dumps(cfg)], env=_env(), cwd=str(workspace)
        )
        dest = workspace / "investigation" / "snapshots" / "R1_running-config.txt"
        outside = tmp_path / "outside.txt"
        inside_repo = execution_context.current_context().program_root / "docs" / "never-written.txt"

        async def work(session):
            read = lambda **rec: _call(session, "terminal_read", {"device": "R1", "recording": rec})
            out = {"status0": await read(action="status")}
            out["outside"] = await read(action="start", path=str(outside))
            out["repo"] = await read(action="start", path=str(inside_repo))
            out["start"] = await read(action="start", path=str(dest))
            terminal.send_to_device("R1", "echo MCP-LAUNCH-DATA-1; echo MCP-LAUNCH-DATA-2", None, True)
            assert rs.wait_until(lambda: "MCP-LAUNCH-DATA-2" in rs.log_bytes("R1", session_name).decode(errors="replace").split("echo MCP")[-1])
            out["normal_read"] = await _call(session, "terminal_read", {"device": "R1", "lines": 20})
            out["status1"] = await read(action="status")
            out["stop"] = await read(action="stop")
            return out

        out = _run(params, work)
    finally:
        rs.cleanup_sessions()
    ws_real = os.path.realpath(workspace)
    assert out["status0"]["state"] == "IDLE" and out["status0"]["allowed_roots"] == [ws_real]
    assert out["outside"]["error_code"] == "DESTINATION_NOT_ALLOWED" and out["outside"]["root_status"] == "valid"
    assert out["repo"]["error_code"] == "DESTINATION_NOT_ALLOWED" and not inside_repo.exists() and not outside.exists()
    assert out["start"]["state"] == "RECORDING" and out["status1"]["state"] == "RECORDING"
    assert "MCP-LAUNCH-DATA-2" in json.dumps(out["normal_read"])  # ordinary terminal reads keep working
    stop = out["stop"]
    assert stop["state"] == "COMPLETED" and stop["root_source"] == "startup_cwd"
    data = dest.read_bytes()
    assert b"MCP-LAUNCH-DATA-1" in data and stop["sha256"] == hashlib.sha256(data).hexdigest()
    assert oct(dest.stat().st_mode & 0o777) == "0o600"

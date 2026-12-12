# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""The external MCP interface must stay compatible with baseline 60d3a4c
(the fixture is that commit's tool list): seven tools, six of them identical
in name, description, input and output schema; terminal_read keeps device and
lines unchanged and only gains the optional `recording` object."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from network_lab_mcp import mcp_server

BASELINE = json.loads((Path(__file__).parent / "fixtures" / "mcp_baseline_60d3a4c_schema.json").read_text())


def current():
    tools = asyncio.run(mcp_server.mcp.list_tools())
    return {t.name: {"input": t.input_schema, "output": getattr(t, "output_schema", None), "description": t.description}
            for t in tools}


def test_exactly_the_seven_baseline_tools():
    assert sorted(current()) == sorted(BASELINE) and len(BASELINE) == 7


def _normalized(entry):
    # Python 3.13 strips docstring indentation at compile time; earlier versions keep it.
    return {**entry, "description": " ".join(entry["description"].split())}


def test_six_tools_are_identical_to_baseline():
    now = current()
    for name in BASELINE:
        if name != "terminal_read":
            assert _normalized(now[name]) == _normalized(BASELINE[name]), name


def test_terminal_read_only_gains_optional_recording():
    old, new = BASELINE["terminal_read"], current()["terminal_read"]
    assert new["output"] == old["output"]
    assert new["input"]["required"] == old["input"]["required"] == ["device"]
    for key, value in old["input"]["properties"].items():
        assert new["input"]["properties"][key] == value  # name, type, default unchanged
    assert set(new["input"]["properties"]) - set(old["input"]["properties"]) == {"recording"}
    assert new["input"]["properties"]["recording"]["default"] is None

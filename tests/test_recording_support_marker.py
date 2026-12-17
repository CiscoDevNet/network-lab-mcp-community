# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""The Recording test helper must not treat the echo of a typed command as that command's output.

The typed line "... ; echo MARKER" is logged before the command runs, so a helper that accepts the marker text
anywhere returns early, and a later log replacement or truncation test then races the delayed output."""

from __future__ import annotations

import pytest

from network_lab_mcp import lab
from tests import recording_support as rs

ECHO_ONLY = b"R1# sleep 1; echo MK1\r\n"
OUTPUT_LINE = ECHO_ONLY + b"MK1\r\nR1# "


def test_input_echo_alone_is_not_the_marker():
    assert not rs.marker_printed(ECHO_ONLY, "MK1")
    assert not rs.marker_printed(b"R1# echo MK1\r\n", "MK1")


def test_marker_on_its_own_output_line_is_found():
    assert rs.marker_printed(OUTPUT_LINE, "MK1")
    assert rs.marker_printed(b"R1# echo MK1\r\n\r\nMK1\r\nR1# ", "MK1")
    assert rs.marker_printed(b"R1# echo MK1\nMK1\nR1# ", "MK1")


def test_bracketed_paste_sequences_around_the_output_line():
    log = b"R1# echo MK1\r\n\x1b[?2004l\rMK1\r\n\x1b[?2004hR1# "
    assert rs.marker_printed(log, "MK1")
    assert not rs.marker_printed(b"R1# echo MK1\r\n\x1b[?2004l\r", "MK1")


def test_other_marker_text_and_partial_lines_are_not_matched():
    assert not rs.marker_printed(b"R1# echo MK1\r\nMK10\r\n", "MK1")
    assert not rs.marker_printed(b"R1# echo MK1\r\nXMK1\r\n", "MK1")
    assert not rs.marker_printed(b"R1# echo MK1\r\nMK1", "MK1")  # line not complete yet
    assert not rs.marker_printed(b"R1# echo MK1\r\nM K1\r\n", "MK1")
    assert not rs.marker_printed(OUTPUT_LINE, "MK2")  # a different command's marker


def test_marker_is_matched_literally():
    assert rs.marker_printed(b"\r\nA.B\r\n", "A.B")
    assert not rs.marker_printed(b"\r\nAxB\r\n", "A.B")
    assert rs.marker_printed(b"\r\nM+K(1)\r\n", "M+K(1)")


def test_run_cmd_waits_for_the_output_of_a_slow_command(monkeypatch):
    monkeypatch.setattr(lab, "verify_device_in_active_topology", lambda device: None)
    try:
        session = rs.open_local_session("R1")
        rs.run_cmd("R1", session, "sleep 0.8", "SLOWMARK")
        # run_cmd returned: the marker's output line, not just its echo, is already recorded.
        assert rs.marker_printed(rs.log_bytes("R1", session), "SLOWMARK")
    finally:
        rs.cleanup_sessions()

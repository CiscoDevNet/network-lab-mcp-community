# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording: allowed roots, destination validation, safe publish,
permissions, authentication gating."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from network_lab_mcp import execution_context
from network_lab_mcp import lab, mcp_server, recording, terminal
from tests import recording_support as rs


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


def start_err(env, path, **kw):
    return rec("R1", action="start", path=str(path), **kw)["error_code"]


def test_empty_explicit_roots_refuse_recording_but_not_terminal(env, monkeypatch):
    # Changed from the pre-zero-configuration test: an *unset* variable now selects the startup working
    # directory (tests/test_recording_default_root.py); a set-but-empty one is still refused, with no fallback.
    s = rs.open_local_session("R1")
    for value in ("", "   "):
        monkeypatch.setenv(recording.ROOTS_ENV, value)
        assert start_err(env, env / "a.txt") == "RECORDING_ROOTS_NOT_CONFIGURED"
    assert rec("R1", action="status")["state"] == "IDLE"
    assert terminal.send_to_device("R1", "echo fine", None, True)["device"] == "R1"
    assert mcp_server.terminal_read("R1")["device"] == "R1"
    assert terminal.list_device_sessions()[0]["device"] == "R1"
    assert terminal.close_device_terminal("R1")["closed"] is True


def test_invalid_or_protected_roots_fail_closed_entirely(env, monkeypatch):
    s = rs.open_local_session("R1")
    repo = str(execution_context.current_context().program_root)
    bad_entries = [
        "relative/dir", str(env / "missing"), repo, str(Path(repo) / "lab"), str(execution_context.current_context().program_root.parent),
        "/", str(recording.STATE_ROOT.parent), str(terminal.LOGS_ROOT), str(env) + "/../work",
    ]
    for bad in bad_entries:
        # a valid root next to a bad one must not enable recording
        monkeypatch.setenv(recording.ROOTS_ENV, os.pathsep.join([str(env), bad]))
        assert start_err(env, env / "a.txt") == "RECORDING_ROOTS_NOT_CONFIGURED", bad
        monkeypatch.setenv(recording.ROOTS_ENV, bad)
        assert start_err(env, env / "a.txt") == "RECORDING_ROOTS_NOT_CONFIGURED", bad
    assert rec("R1", action="status")["state"] == "IDLE"


def test_multiple_roots_with_pathsep(env, monkeypatch, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    s = rs.open_local_session("R1")
    monkeypatch.setenv(recording.ROOTS_ENV, os.pathsep.join([str(env), str(other)]))
    assert rec("R1", action="start", path=str(other / "x.txt"))["state"] == "RECORDING"


@pytest.mark.parametrize(
    "make,code",
    [
        (lambda e: "relative.txt", "DESTINATION_NOT_ALLOWED"),
        (lambda e: str(e) + "/../escape.txt", "DESTINATION_NOT_ALLOWED"),
        (lambda e: str(e.parent / "outside.txt"), "DESTINATION_NOT_ALLOWED"),
        (lambda e: str(e) + "x/f.txt", "DESTINATION_NOT_ALLOWED"),
        (lambda e: str(e / "nope" / "f.txt"), "DESTINATION_PARENT_MISSING"),
        (lambda e: str(e), "DESTINATION_NOT_ALLOWED"),
        (lambda e: str(e / "dir"), "DESTINATION_EXISTS"),
        (lambda e: str(e / "file.txt"), "DESTINATION_EXISTS"),
        (lambda e: str(e / "link.txt"), "DESTINATION_EXISTS"),
        (lambda e: str(e / "fifo"), "DESTINATION_EXISTS"),
        (lambda e: str(e / "linkdir" / "f.txt"), "DESTINATION_UNSAFE"),
        (lambda e: str(e / "file.txt" / "f.txt"), "DESTINATION_UNSAFE"),
    ],
)
def test_destination_refusals(env, make, code):
    (env / "dir").mkdir()
    (env / "file.txt").write_text("keep")
    (env / "link.txt").symlink_to(env / "file.txt")
    (env / "linkdir").symlink_to(env / "dir")
    os.mkfifo(env / "fifo")
    s = rs.open_local_session("R1")
    assert start_err(env, make(env)) == code
    assert rec("R1", action="status")["state"] == "IDLE"
    assert (env / "file.txt").read_text() == "keep" and not list((env / "dir").iterdir())


def test_symlink_destination_never_followed_when_racing(env, tmp_path):
    s = rs.open_local_session("R1")
    target = tmp_path / "victim.txt"
    target.write_text("victim")
    dest = env / "race.txt"
    rec("R1", action="start", path=str(dest))
    dest.symlink_to(target)  # appears after validation
    result = rec("R1", action="stop")
    assert result["error_code"] == "DESTINATION_EXISTS" and target.read_text() == "victim"
    assert dest.is_symlink()


def test_parent_replaced_by_symlink_after_start(env, tmp_path, monkeypatch):
    s = rs.open_local_session("R1")
    sub = env / "sub"
    sub.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    rec("R1", action="start", path=str(sub / "f.txt"))
    sub.rename(env / "sub.moved")
    sub.symlink_to(elsewhere)
    result = rec("R1", action="stop")
    assert result["error_code"] == "DESTINATION_UNSAFE" and result["retryable"] is True
    assert list(elsewhere.iterdir()) == []


def test_destination_appears_between_ready_and_publish(env, monkeypatch):
    s = rs.open_local_session("R1")
    dest = env / "late.txt"
    rec("R1", action="start", path=str(dest))
    real = recording._fault_point

    def hook(name):
        if name == "ready":
            dest.write_text("late arrival")

    monkeypatch.setattr(recording, "_fault_point", hook)
    result = rec("R1", action="stop")
    assert result["error_code"] == "DESTINATION_EXISTS" and dest.read_text() == "late arrival"
    assert [p.name for p in env.iterdir()] == ["late.txt"]  # our temp file was cleaned up


def test_publish_requires_hardlink_support_else_fails_safe(env, monkeypatch):
    s = rs.open_local_session("R1")
    monkeypatch.setattr(os, "supports_dir_fd", set())
    assert start_err(env, env / "a.txt") == "DESTINATION_UNSAFE"
    assert list(env.iterdir()) == []


def test_state_dir_and_files_permissions(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "p.txt"))
    assert stat.S_IMODE(recording.STATE_ROOT.stat().st_mode) == 0o700
    state_path, lock_path = recording._paths("R1")
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
    rec("R1", action="stop")
    assert stat.S_IMODE((env / "p.txt").stat().st_mode) == 0o600


def test_state_file_names_are_deterministic_and_collision_free(env):
    a, b = recording._paths("R1")[0], recording._paths("r1")[0]
    assert a != b and a.parent == recording.STATE_ROOT and "/" not in a.name
    assert recording._paths("R1")[0] == a


def test_responses_never_contain_content_or_internal_paths(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "n.txt"))
    rs.run_cmd("R1", s, "echo SECRET-LOOKING-OUTPUT", "N1")
    done = rec("R1", action="stop")
    blob = repr(done)
    assert "SECRET-LOOKING-OUTPUT" not in blob and ".network-lab-recording" not in blob
    assert str(terminal.LOGS_ROOT) not in blob
    assert set(done) == set(recording._RESULT_KEYS)


def test_status_is_read_only(env):
    s = rs.open_local_session("R1")
    rec("R1", action="start", path=str(env / "n.txt"))
    state_path = recording._paths("R1")[0]
    before = (state_path.read_bytes(), state_path.stat().st_mtime_ns)
    for _ in range(3):
        rec("R1", action="status")
    assert (state_path.read_bytes(), state_path.stat().st_mtime_ns) == before
    terminal.close_device_terminal("R1")
    assert terminal.list_device_sessions() == []  # status never creates a session
    assert rec("R1", action="status")["state"] == "RECORDING"
    assert terminal.list_device_sessions() == []

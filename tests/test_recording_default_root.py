# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording zero configuration: the startup working directory is the
default root when NETWORK_LAB_RECORDING_ROOTS is unset; explicit settings win
and never fall back; unsafe roots are refused with a stable reason; protected
areas (existing or not yet created) stay unwritable even when the default root
is one of their ancestors."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from network_lab_mcp import execution_context
from network_lab_mcp import lab, mcp_server, recording, recording_roots, terminal
from tests import recording_support as rs


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    """An isolated workspace used as the process's startup directory, ROOTS_ENV unset."""
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.delenv(recording.ROOTS_ENV, raising=False)
    monkeypatch.setattr(recording_roots, "STARTUP", recording_roots.capture(str(work)))
    rs.fast_sync(monkeypatch)
    monkeypatch.setattr(lab, "verify_device_in_active_topology", lambda d: None)
    yield work
    rs.cleanup_sessions()


def rec(device="R1", **kw):
    return mcp_server.terminal_read(device, recording=kw)


def status():
    return rec(action="status")


def test_default_root_is_the_startup_directory_and_saves_there(ws):
    s = rs.open_local_session("R1")
    (ws / "investigation" / "snapshots").mkdir(parents=True)
    st = status()
    assert (st["root_source"], st["root_status"], st["root_reason"]) == ("startup_cwd", "valid", None)
    assert st["allowed_roots"] == [os.path.realpath(ws)]
    dest = ws / "investigation" / "snapshots" / "R1_running-config.txt"
    assert rec(action="start", path=str(dest))["state"] == "RECORDING"
    rs.run_cmd("R1", s, "echo DEFAULT-ROOT-DATA", "DR1")
    done = rec(action="stop")
    assert done["state"] == "COMPLETED" and "DEFAULT-ROOT-DATA" in dest.read_text()
    assert done["root_source"] == "startup_cwd" and done["root_status"] == "valid"


def test_outside_the_default_root_is_refused_and_the_root_stays_valid(ws, tmp_path):
    rs.open_local_session("R1")
    out = tmp_path / "elsewhere"
    out.mkdir()
    refused = rec(action="start", path=str(out / "x.txt"))
    assert refused["error_code"] == "DESTINATION_NOT_ALLOWED"
    assert refused["root_status"] == "valid" and refused["allowed_roots"] == [os.path.realpath(ws)]
    assert not (out / "x.txt").exists()


def test_chdir_after_startup_does_not_move_the_root(ws, tmp_path, monkeypatch):
    rs.open_local_session("R1")
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    monkeypatch.setenv("PWD", str(other))  # a misleading PWD is never trusted either
    assert status()["allowed_roots"] == [os.path.realpath(ws)]
    assert rec(action="start", path=str(other / "y.txt"))["error_code"] == "DESTINATION_NOT_ALLOWED"


def test_explicit_setting_wins_and_adds_no_default(ws, tmp_path, monkeypatch):
    rs.open_local_session("R1")
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    monkeypatch.setenv(recording.ROOTS_ENV, str(explicit))
    st = status()
    assert (st["root_source"], st["root_status"]) == ("explicit_env", "valid") and st["allowed_roots"] == [str(explicit)]
    assert rec(action="start", path=str(ws / "z.txt"))["error_code"] == "DESTINATION_NOT_ALLOWED"  # startup dir not added
    assert rec(action="start", path=str(explicit / "z.txt"))["state"] == "RECORDING"


@pytest.mark.parametrize("value,reason", [("", "empty_explicit_setting"), ("  ", "empty_explicit_setting"),
                                           ("relative/x", "invalid_explicit_setting")])
def test_empty_or_invalid_explicit_setting_never_falls_back(ws, monkeypatch, value, reason):
    rs.open_local_session("R1")
    monkeypatch.setenv(recording.ROOTS_ENV, value)
    st = status()
    assert (st["root_source"], st["root_status"], st["root_reason"], st["allowed_roots"]) == ("explicit_env", "invalid", reason, [])
    assert value.strip() not in (st["error_reason"] or "x") or not value.strip()  # the raw value is not echoed
    assert rec(action="start", path=str(ws / "n.txt"))["error_code"] == "RECORDING_ROOTS_NOT_CONFIGURED"
    assert not (ws / "n.txt").exists()


def test_multiple_explicit_roots_still_work(ws, tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    monkeypatch.setenv(recording.ROOTS_ENV, os.pathsep.join([str(a), str(b)]))
    assert status()["allowed_roots"] == [str(a), str(b)]


def _problem(path, protected=None):
    return recording_roots.default_root_problem(os.path.realpath(path), protected or [], recording._within)


def test_overbroad_default_roots_are_refused_with_reasons(tmp_path, monkeypatch):
    assert _problem("/") == "filesystem_root"
    home = os.path.realpath(os.path.expanduser("~"))
    assert _problem(home) == "home_directory"
    assert _problem("/tmp") == "shared_temp"
    # the directory that holds home directories is a broad shared area (independent of where this run's HOME is)
    for area in ("/Users", "/home"):
        if os.path.isdir(area):
            assert _problem(area) == "shared_area"
    assert _problem("/usr/local") == "system_area" or not os.path.isdir("/usr/local")
    assert _problem(tmp_path) is None  # an isolated test workspace is fine
    # HOME env pointing elsewhere: both homes are refused, and a missing/odd HOME does not unlock the OS one
    # (the OS home comes from the account database, not from this run's isolated HOME)
    import pwd

    os_home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    other = tmp_path / "fakehome"
    other.mkdir()
    monkeypatch.setenv("HOME", str(other))
    assert _problem(other) == "home_directory" and _problem(os_home) == "home_directory"
    monkeypatch.setenv("HOME", "/nonexistent-home")
    assert _problem(os_home) == "home_directory"
    monkeypatch.delenv("HOME")
    assert _problem(os_home) == "home_directory"


def test_home_alias_by_symlink_is_still_the_home(tmp_path):
    home = os.path.realpath(os.path.expanduser("~"))
    link = tmp_path / "homelink"
    link.symlink_to(home)
    assert recording_roots.capture(str(link))["path"] == home  # a symlink start resolves to the physical directory
    assert _problem(link) == "home_directory"


def test_home_unknown_fails_closed(tmp_path, monkeypatch):
    def boom(uid):
        raise KeyError(uid)

    monkeypatch.setattr(recording_roots.pwd, "getpwuid", boom)
    assert _problem(tmp_path) == "home_directory_unavailable"


def test_repository_and_protected_startup_directories_are_refused(monkeypatch):
    repo = str(execution_context.current_context().program_root)
    for d in (repo, os.path.join(repo, "lab"), os.path.join(repo, "src")):
        monkeypatch.delenv(recording.ROOTS_ENV, raising=False)
        monkeypatch.setattr(recording_roots, "STARTUP", recording_roots.capture(d))
        info = recording.root_info()
        assert (info["source"], info["status"], info["reason"], info["roots"]) == ("startup_cwd", "invalid", "protected_path", [])


def test_unavailable_deleted_and_replaced_startup_directory(tmp_path, monkeypatch):
    monkeypatch.delenv(recording.ROOTS_ENV, raising=False)
    monkeypatch.setattr(recording_roots, "STARTUP", {"ok": False, "reason": "cwd_unavailable"})
    info = recording.root_info()
    assert (info["status"], info["reason"]) == ("unavailable", "cwd_unavailable") and info["roots"] == []
    w = tmp_path / "w"
    w.mkdir()
    monkeypatch.setattr(recording_roots, "STARTUP", recording_roots.capture(str(w)))
    assert recording.root_info()["status"] == "valid"
    w.rmdir()
    info = recording.root_info()
    assert (info["status"], info["reason"], info["roots"]) == ("invalidated", "directory_missing", [])
    w.mkdir()  # same path, a different directory: never re-enabled
    info = recording.root_info()
    assert (info["status"], info["reason"]) == ("invalidated", "directory_replaced")


def test_status_is_read_only_and_creates_no_state(ws):
    rs.open_local_session("R1")
    before = sorted(p.name for p in recording.STATE_ROOT.glob("*")) if recording.STATE_ROOT.exists() else []
    for _ in range(3):
        assert status()["state"] == "IDLE"
    after = sorted(p.name for p in recording.STATE_ROOT.glob("*")) if recording.STATE_ROOT.exists() else []
    assert before == after == [] or before == after


# ---------------------------------------------------------------- protected areas below an ancestor root


@pytest.fixture()
def fake_repo(ws, monkeypatch):
    """A protected area (and a not-yet-created one) inside the default root."""
    prot = ws / "network-lab-mcp"
    (prot / "lab").mkdir(parents=True)
    (ws / "project-a").mkdir()
    reserved = ws / "reserved-internal-state"  # a protected path that does not exist yet
    real = os.path.realpath
    monkeypatch.setattr(recording, "_protected_dirs", lambda: [real(prot), real(prot / "lab"), str(reserved.parent / reserved.name)])
    return ws, prot, reserved


def test_ancestor_default_root_allows_only_unprotected_destinations(fake_repo):
    ws, prot, reserved = fake_repo
    rs.open_local_session("R1")
    assert status()["root_status"] == "valid"  # an ancestor of a protected area is a usable root
    for bad in (prot / "out.txt", prot / "lab" / "out.txt", reserved / "out.txt", reserved):
        assert rec(action="start", path=str(bad))["error_code"] in ("DESTINATION_NOT_ALLOWED", "DESTINATION_PARENT_MISSING"), bad
    assert not reserved.exists() and not (prot / "out.txt").exists()
    # an existing parent that is the protected directory, or reached through a case alias
    alias = Path(str(prot).replace("network-lab-mcp", "NETWORK-LAB-MCP"))
    assert rec(action="start", path=str(alias / "o.txt"))["error_code"] in ("DESTINATION_NOT_ALLOWED", "DESTINATION_PARENT_MISSING")
    assert rec(action="start", path=str(ws / "project-a" / "ok.txt"))["state"] == "RECORDING"


def test_a_file_may_not_occupy_a_reserved_path_or_block_it(ws, monkeypatch):
    rs.open_local_session("R1")
    reserved = ws / "reserved-internal-state"
    deep = ws / "area" / "inner" / "state"  # reserved path whose parent directories do not exist yet
    real = os.path.realpath
    monkeypatch.setattr(recording, "_protected_dirs", lambda: [real(reserved), real(deep)])
    assert rec(action="start", path=str(reserved))["error_code"] == "DESTINATION_NOT_ALLOWED"  # occupy by the file itself
    (ws / "area").mkdir()
    assert rec(action="start", path=str(ws / "area" / "inner"))["error_code"] == "DESTINATION_NOT_ALLOWED"  # block the ancestor
    assert not reserved.exists() and not (ws / "area" / "inner").exists()
    assert rec(action="start", path=str(ws / "area" / "fine.txt"))["state"] == "RECORDING"


def test_a_reserved_path_created_after_startup_is_protected(fake_repo):
    ws, prot, reserved = fake_repo
    rs.open_local_session("R1")
    reserved.mkdir()  # an external actor creates it later
    assert rec(action="start", path=str(reserved / "o.txt"))["error_code"] == "DESTINATION_NOT_ALLOWED"
    assert not (reserved / "o.txt").exists()


def test_symlink_into_a_protected_area_is_refused(fake_repo):
    ws, prot, reserved = fake_repo
    rs.open_local_session("R1")
    (ws / "project-a" / "lnk").symlink_to(prot / "lab")
    assert rec(action="start", path=str(ws / "project-a" / "lnk" / "o.txt"))["error_code"] == "DESTINATION_UNSAFE"
    assert not (prot / "lab" / "o.txt").exists()


def test_protected_area_appearing_before_stop_blocks_the_write(fake_repo):
    ws, prot, reserved = fake_repo
    rs.open_local_session("R1")
    sub = ws / "project-a" / "sub"
    sub.mkdir()
    assert rec(action="start", path=str(sub / "late.txt"))["state"] == "RECORDING"
    # the destination's directory becomes the protected one before the save (moved/renamed into place)
    real = os.path.realpath
    import unittest.mock as m
    with m.patch.object(recording, "_protected_dirs", lambda: [real(sub)]):
        refused = rec(action="stop")
    assert refused["error_code"] == "DESTINATION_NOT_ALLOWED" and refused["state"] == "RECORDING"
    assert not (sub / "late.txt").exists()
    assert rec(action="stop")["state"] == "COMPLETED"  # recoverable: nothing was persisted by the refusal


def test_retry_and_recovery_paths_use_the_same_checks(fake_repo):
    ws, prot, reserved = fake_repo
    rs.open_local_session("R1")
    dest = ws / "project-a" / "r.txt"
    rec(action="start", path=str(dest))
    dest.write_text("someone else's")  # the save fails: destination appeared
    failed = rec(action="stop")
    assert failed["state"] == "FAILED" and failed["error_code"] == "DESTINATION_EXISTS" and failed["retryable"] is True
    refused = rec(action="stop", path=str(prot / "lab" / "r.txt"))
    assert refused["error_code"] == "DESTINATION_NOT_ALLOWED" and refused["state"] == "FAILED"
    assert not (prot / "lab" / "r.txt").exists()
    ok = rec(action="stop", path=str(ws / "project-a" / "r2.txt"))
    assert ok["state"] == "COMPLETED"


# ---------------------------------------------------------------- other workspaces, other processes


def test_other_workspace_stop_is_refused_without_changing_anything_and_origin_recovers(ws, tmp_path, monkeypatch):
    s = rs.open_local_session("R1")
    dest = ws / "orig.txt"
    rec(action="start", path=str(dest))
    rs.run_cmd("R1", s, "echo ORIGIN-DATA", "OD1")
    path = recording._paths("R1")[0]
    before = path.read_text()
    other = tmp_path / "other-ws"
    other.mkdir()
    monkeypatch.setattr(recording_roots, "STARTUP", recording_roots.capture(str(other)))  # "process B"
    assert status()["state"] == "RECORDING" and status()["path"] == str(dest)  # shared per-device state is visible
    refused = rec(action="stop")
    assert refused["error_code"] == "DESTINATION_NOT_ALLOWED" and refused["state"] == "RECORDING"
    assert refused["root_status"] == "valid" and refused["allowed_roots"] == [os.path.realpath(other)]
    assert path.read_text() == before  # no stop request, no boundary, no FAILED
    assert rec(action="stop", path=str(other / "x.txt"))["error_code"] == "PATH_CHANGE_NOT_ALLOWED"  # no path change here
    monkeypatch.setattr(recording_roots, "STARTUP", recording_roots.capture(str(ws)))  # back in the origin workspace
    done = rec(action="stop")
    assert done["state"] == "COMPLETED" and "ORIGIN-DATA" in dest.read_text()
    import hashlib
    assert done["sha256"] == hashlib.sha256(dest.read_bytes()).hexdigest()


def test_recovery_by_explicit_root_after_a_different_workspace(ws, tmp_path, monkeypatch):
    s = rs.open_local_session("R1")
    dest = ws / "orig2.txt"
    rec(action="start", path=str(dest))
    other = tmp_path / "other2"
    other.mkdir()
    monkeypatch.setattr(recording_roots, "STARTUP", recording_roots.capture(str(other)))
    assert rec(action="stop")["error_code"] == "DESTINATION_NOT_ALLOWED"
    monkeypatch.setenv(recording.ROOTS_ENV, str(ws))
    assert rec(action="stop")["state"] == "COMPLETED"


def test_separate_processes_with_different_startup_directories(ws, tmp_path, monkeypatch):
    s = rs.open_local_session("R1")
    other = tmp_path / "proc-b"
    other.mkdir()
    dest = ws / "a.txt"
    rec(action="start", path=str(dest))
    code, res, err = rs.child("R1", {"action": "stop"}, startup=str(other))
    assert code == 0 and res["error_code"] == "DESTINATION_NOT_ALLOWED" and res["state"] == "RECORDING", (res, err)
    assert res["allowed_roots"] == [os.path.realpath(other)]
    code, res, err = rs.child("R1", {"action": "stop"}, startup=str(ws))
    assert code == 0 and res["state"] == "COMPLETED" and dest.exists(), (res, err)

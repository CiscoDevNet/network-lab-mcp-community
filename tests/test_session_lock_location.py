# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Where the session locks live: one resolver and one safety judgement shared by
lock acquisition and the doctor, one identity for every spelling of a socket
directory, and refusal of locations other users could redirect."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

import pytest

from network_lab_mcp import diagnostics, session_locks


def private_directory(path: Path) -> Path:
    """Create a directory that is safe as a lock location ancestor whatever the umask is.

    A bare mkdir() asks for 0777 and the umask decides the rest (0775 under the common
    umask 0002), which the lock location check correctly refuses as modifiable by others."""
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    return path


@pytest.fixture
def base(tmp_path, monkeypatch):
    short = private_directory(Path(os.environ["TMUX_TMPDIR"]) / f"loc-{tmp_path.name[-8:]}")
    monkeypatch.setenv("TMUX_TMPDIR", str(short))
    return short


def tree(root: Path) -> list:
    return sorted((str(p.relative_to(root)), stat.S_IMODE(p.lstat().st_mode)) for p in root.rglob("*"))


# ---- identity across path spellings ----------------------------------------


def test_every_spelling_of_one_directory_gives_one_lock_identity(base, tmp_path):
    alias = base.parent / f"alias-{tmp_path.name[-8:]}"
    os.symlink(base, alias)
    (base / "sub").mkdir()
    spellings = [str(base), str(alias), f"{base}/", f"{base}/sub/..", f"{alias}/sub/.."]
    paths = {session_locks.lock_path("sock", "network-lab-device-R1", {"TMUX_TMPDIR": s}) for s in spellings}
    assert len(paths) == 1


@pytest.mark.skipif(not os.path.isdir("/private/tmp"), reason="the macOS /tmp -> /private/tmp link does not exist on this system")
def test_macos_tmp_and_private_tmp_are_one_identity_and_are_accepted():
    a = session_locks.lock_path("sock", "n", {"TMUX_TMPDIR": "/tmp"})
    b = session_locks.lock_path("sock", "n", {"TMUX_TMPDIR": "/private/tmp"})
    assert a == b
    assert session_locks.inspect_lock_location({"TMUX_TMPDIR": "/tmp"}).state in ("ok", "absent")
    assert session_locks.inspect_lock_location({"TMUX_TMPDIR": "/private/tmp"}).state in ("ok", "absent")


@pytest.mark.skipif(not os.path.isdir("/private/var/tmp"), reason="the macOS /var -> /private/var link does not exist on this system")
def test_macos_var_and_private_var_are_one_identity_and_are_accepted():
    a = session_locks.lock_path("sock", "n", {"TMUX_TMPDIR": "/var/tmp"})
    b = session_locks.lock_path("sock", "n", {"TMUX_TMPDIR": "/private/var/tmp"})
    assert a == b
    assert session_locks.inspect_lock_location({"TMUX_TMPDIR": "/var/tmp"}).state in ("ok", "absent")


def test_a_symlinked_parent_is_judged_by_where_it_leads(base, tmp_path):
    real = private_directory(base / "real")
    link = base / "link"
    os.symlink(real, link)
    assert session_locks.inspect_lock_location({"TMUX_TMPDIR": str(link)}).state == "absent"


def test_identity_does_not_depend_on_the_tmux_server_being_alive(base):
    first = session_locks.lock_path("sock", "network-lab-device-R1")
    # (a pure function of directory, socket and session: no server pid or start time is involved)
    assert session_locks.lock_path("sock", "network-lab-device-R1") == first


# ---- unsafe locations are refused -------------------------------------------


def test_a_parent_directory_others_can_modify_is_refused(base, monkeypatch):
    shared = base / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    inner = shared / "tmux"
    inner.mkdir()
    location = session_locks.inspect_lock_location({"TMUX_TMPDIR": str(inner)})
    assert location.state == "unsafe" and "can be modified by other users" in location.detail
    monkeypatch.setenv("TMUX_TMPDIR", str(inner))
    with pytest.raises(session_locks.SessionLockError, match="can be modified"):
        session_locks.ProcessLock(session_locks.lock_path("s", "n"), "x").acquire()
    assert not (inner / f"{session_locks.LOCK_DIRECTORY_PREFIX}{os.getuid()}").exists()


def test_a_sticky_shared_directory_like_tmp_is_accepted(base):
    sticky = base / "sticky"
    sticky.mkdir()
    os.chmod(sticky, 0o1777)
    assert session_locks.inspect_lock_location({"TMUX_TMPDIR": str(sticky)}).state == "absent"


def test_a_parent_owned_by_another_user_is_refused(base, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(os, "getuid", lambda: 4242)
        location = session_locks.inspect_lock_location()
    assert location.state == "unsafe" and "another user" in location.detail


def test_a_lock_directory_owned_by_another_user_is_refused(base, monkeypatch):
    os.mkdir(base / f"{session_locks.LOCK_DIRECTORY_PREFIX}4242", 0o700)  # the name for the uid it is judged as
    monkeypatch.setattr(session_locks, "_chain_problem", lambda _base: None)
    with monkeypatch.context() as m:
        m.setattr(os, "getuid", lambda: 4242)
        location = session_locks.inspect_lock_location()
    assert location.state == "unsafe" and "not owned by this user" in location.detail


def test_the_lock_directory_must_be_private_and_not_a_link(base, tmp_path):
    directory = session_locks.lock_directory()
    os.mkdir(directory, 0o700)
    os.chmod(directory, 0o750)
    assert session_locks.inspect_lock_location().state == "unsafe"
    os.rmdir(directory)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, directory)
    location = session_locks.inspect_lock_location()
    assert location.state == "unsafe" and "symbolic link" in location.detail


def test_a_missing_base_directory_is_unsafe_not_created(base):
    gone = base / "does-not-exist"
    location = session_locks.inspect_lock_location({"TMUX_TMPDIR": str(gone)})
    assert location.state == "unsafe"
    assert not gone.exists()


# ---- the lock file ----------------------------------------------------------


def test_a_lock_file_removed_between_open_and_lock_is_noticed(base, monkeypatch):
    path = session_locks.lock_path("s", "n")
    real_flock = session_locks.fcntl.flock
    calls = []

    def flock_then_lose_the_file(fd, op):
        real_flock(fd, op)
        if not calls and op & session_locks.fcntl.LOCK_EX:
            calls.append(1)
            os.unlink(path)  # e.g. a temporary-file cleaner

    monkeypatch.setattr(session_locks.fcntl, "flock", flock_then_lose_the_file)
    lock = session_locks.ProcessLock(path, "x")
    lock.acquire()
    try:
        held, named = os.fstat(lock._fd), os.lstat(path)
        assert (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino)
        # and the lock really excludes: another holder of the file now in place cannot get it
        other = session_locks.ProcessLock(path, "y")
        assert other.acquire(blocking=False) is False
    finally:
        lock.release()


def test_a_leftover_lock_file_from_an_earlier_run_is_reused(base):
    path = session_locks.lock_path("s", "n")
    for _ in range(3):
        with session_locks.ProcessLock(path, "x"):
            pass
    assert os.path.exists(path) and os.stat(path).st_size == 0


def test_a_lock_file_with_extra_links_or_foreign_type_is_refused(base, tmp_path):
    path = session_locks.lock_path("s", "n")
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    Path(path).write_text("")
    os.link(path, tmp_path / "second-name")
    with pytest.raises(session_locks.SessionLockError, match="plain file"):
        session_locks.ProcessLock(path, "x").acquire()


# ---- doctor: same resolver, read only ----------------------------------------


def test_doctor_reports_an_absent_directory_as_normal_and_creates_nothing(base):
    before = tree(base.parent)
    (check,) = diagnostics._check_session_lock_directory()
    assert check.status == diagnostics.PASS and "not created yet" in check.detail
    assert str(base) in check.detail
    assert tree(base.parent) == before
    assert not os.path.exists(session_locks.lock_directory())


def test_doctor_reports_an_existing_safe_directory_with_owner_and_mode(base):
    with session_locks.ProcessLock(session_locks.lock_path("s", "n"), "x"):
        pass
    before = tree(base)
    (check,) = diagnostics._check_session_lock_directory()
    assert check.status == diagnostics.PASS and "0700" in check.detail and "owner this user" in check.detail
    assert tree(base) == before  # no lock file was created or touched by looking


def test_doctor_and_acquisition_agree_that_an_unsafe_directory_is_unsafe(base, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, session_locks.lock_directory())
    (check,) = diagnostics._check_session_lock_directory()
    assert check.status == diagnostics.FAIL and "symbolic link" in check.detail
    with pytest.raises(session_locks.SessionLockError, match="symbolic link"):
        session_locks.ProcessLock(session_locks.lock_path("s", "n"), "x").acquire()
    assert list(elsewhere.iterdir()) == []


def test_doctor_says_so_when_the_directory_cannot_be_examined(base, monkeypatch):
    def refuse(_base):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(session_locks, "_chain_problem", refuse)
    (check,) = diagnostics._check_session_lock_directory()
    assert check.status == diagnostics.NOT_TESTED and "could not be diagnosed" in check.detail


def test_a_lock_file_that_never_stays_put_stops_with_an_error(base, monkeypatch):
    path = session_locks.lock_path("s", "n")
    monkeypatch.setattr(session_locks, "_is_current_lock_file", lambda fd, p: False)
    with pytest.raises(session_locks.SessionLockError, match="keeps changing"):
        session_locks.ProcessLock(path, "x").acquire()


def test_many_processes_taking_the_first_lock_of_a_new_directory_all_succeed(base):
    """Regression: on macOS creating the same lock file from several processes at once
    through a directory descriptor failed with ENOENT on first use."""
    import subprocess
    import sys
    import time

    src = str(Path(__file__).resolve().parent.parent / "src")
    code = (
        "import sys, time\nsys.path.insert(0, %r)\n"
        "from network_lab_mcp import session_locks as s\n"
        "while time.time() < float(sys.argv[1]): pass\n"
        "with s.ProcessLock(s.lock_path('sock', 'name'), 'x'): print('ok')\n" % src
    )
    for round_ in range(4):
        env = {**os.environ, "TMUX_TMPDIR": str(base / f"round{round_}")}
        private_directory(base / f"round{round_}")
        at = str(time.time() + 1.0)
        procs = [
            subprocess.Popen([sys.executable, "-c", code, at], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(8)
        ]
        results = [p.communicate(timeout=60) for p in procs]
        assert all(out.strip() == "ok" for out, _ in results), results


def test_the_whole_doctor_run_changes_nothing_on_disk_and_reports_the_lock_directory(base, capsys):
    home = Path(os.environ["HOME"])
    before = (tree(home), tree(base.parent))
    checks = diagnostics.run_checks()
    assert (tree(home), tree(base.parent)) == before
    assert any(c.name == "Session lock directory" for c in checks)
    assert not (home / ".network-lab").exists()
    assert not os.path.exists(session_locks.lock_directory())

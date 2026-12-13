# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Cross-process session locks, exercised with real processes. No tmux server
and no device is involved; lock files live in the per-run isolation root."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from network_lab_mcp import session_locks, terminal

SRC = str(Path(__file__).resolve().parent.parent / "src")

HOLDER = r"""
import sys, time
sys.path.insert(0, %(src)r)
from network_lab_mcp import session_locks as s
lock = s.ProcessLock(sys.argv[1], "held")
lock.acquire()
print("LOCKED", flush=True)
time.sleep(float(sys.argv[2]))
"""


def hold(path: str, seconds: float = 30) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER % {"src": SRC}, path, str(seconds)], stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout.readline().strip() == "LOCKED"
    return proc


@pytest.fixture
def base(tmp_path, monkeypatch):
    short = Path(os.environ["TMUX_TMPDIR"]) / f"lk-{tmp_path.name[-8:]}"
    # An explicit mode: a bare mkdir() gives 0775 under umask 0002, which the lock location check refuses.
    short.mkdir(mode=0o700)
    short.chmod(0o700)
    monkeypatch.setenv("TMUX_TMPDIR", str(short))
    return short


def test_identity_is_socket_and_session_not_the_caller(base, monkeypatch, tmp_path):
    a = session_locks.lock_path("network-lab-mcp", "network-lab-device-R1")
    monkeypatch.chdir(tmp_path)  # a different working directory / start path
    assert session_locks.lock_path("network-lab-mcp", "network-lab-device-R1") == a
    assert session_locks.lock_path("network-lab-mcp", "network-lab-device-R2") != a
    assert session_locks.lock_path("other-socket", "network-lab-device-R1") != a
    monkeypatch.setenv("TMUX_TMPDIR", str(base.parent))
    assert session_locks.lock_path("network-lab-mcp", "network-lab-device-R1") != a  # a different tmux socket directory


def test_lock_name_is_a_hash_and_directory_is_outside_any_data_root(base):
    path = session_locks.lock_path("../../etc", "../passwd")
    assert os.path.dirname(path) == session_locks.lock_directory()
    assert os.path.basename(path).endswith(".lock") and "/" not in os.path.basename(path)[:-5] and ".." not in path
    assert ".network-lab" not in path


def test_a_second_process_cannot_take_a_held_lock_and_gets_it_after_release(base):
    path = session_locks.lock_path("s", "network-lab-device-R1")
    holder = hold(path, 30)
    try:
        mine = session_locks.ProcessLock(path, "x")
        assert mine.acquire(blocking=False) is False
        with pytest.raises(session_locks.SessionLockError, match="did not become free"):
            mine.acquire(timeout=0.2)
    finally:
        holder.send_signal(signal.SIGTERM)
        holder.wait(10)
    assert mine.acquire(blocking=False) is True
    mine.release()


def test_a_crashed_holder_releases_the_lock(base):
    path = session_locks.lock_path("s", "network-lab-device-R1")
    holder = hold(path, 60)
    holder.kill()  # no cleanup code runs
    holder.wait(10)
    lock = session_locks.ProcessLock(path, "x")
    assert lock.acquire(blocking=False) is True
    lock.release()


def test_lock_file_remains_and_is_private_and_empty(base):
    path = session_locks.lock_path("s", "n")
    with session_locks.ProcessLock(path, "x"):
        pass
    assert os.stat(path).st_size == 0 and (os.stat(path).st_mode & 0o777) == 0o600
    assert (os.stat(session_locks.lock_directory()).st_mode & 0o777) == 0o700
    with session_locks.ProcessLock(path, "x"):  # reusing the same inode
        pass


def test_different_sessions_and_sockets_do_not_contend(base):
    held = hold(session_locks.lock_path("s", "network-lab-device-R1"), 30)
    try:
        for socket, session in (("s", "network-lab-device-R2"), ("t", "network-lab-device-R1")):
            lock = session_locks.ProcessLock(session_locks.lock_path(socket, session), "x")
            assert lock.acquire(blocking=False) is True
            lock.release()
    finally:
        held.kill()
        held.wait(10)


def test_threads_of_one_process_are_still_serialized(base):
    lock = session_locks.ProcessLock(session_locks.lock_path("s", "n"), "x")
    inside, overlap = [], []

    def work():
        with lock:
            inside.append(1)
            if len(inside) > 1:
                overlap.append(1)
            time.sleep(0.02)
            inside.pop()

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert not overlap


def test_symlinked_lock_file_is_refused_and_its_target_untouched(base, tmp_path):
    path = session_locks.lock_path("s", "n")
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    target = tmp_path / "victim"
    target.write_text("keep")
    os.symlink(target, path)
    with pytest.raises(session_locks.SessionLockError, match="symbolic link"):
        session_locks.ProcessLock(path, "x").acquire()
    assert target.read_text() == "keep"


def test_symlinked_or_open_lock_directory_is_refused(base, tmp_path):
    directory = session_locks.lock_directory()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, directory)
    with pytest.raises(session_locks.SessionLockError):
        session_locks.ProcessLock(session_locks.lock_path("s", "n"), "x").acquire()
    assert list(elsewhere.iterdir()) == []
    os.unlink(directory)
    os.mkdir(directory, 0o755)
    os.chmod(directory, 0o755)
    with pytest.raises(session_locks.SessionLockError, match="accessible to other users"):
        session_locks.ProcessLock(session_locks.lock_path("s", "n"), "x").acquire()


def test_a_failed_acquire_leaves_the_thread_lock_usable(base):
    path = session_locks.lock_path("s", "n")
    holder = hold(path, 30)
    lock = session_locks.ProcessLock(path, "x")
    with pytest.raises(session_locks.SessionLockError):
        lock.acquire(timeout=0.1)
    assert not lock.locked()
    holder.kill()
    holder.wait(10)
    assert lock.acquire(blocking=False)
    lock.release()


def test_terminal_session_lock_is_shared_across_processes_and_times_out_as_terminal_error(base, monkeypatch):
    name = terminal.derive_production_session_name("R1")
    path = session_locks.lock_path(terminal._tmux_socket_name(), name)
    assert terminal._session_lock(name).path == path
    holder = hold(path, 30)
    try:
        monkeypatch.setattr(terminal, "SESSION_LOCK_TIMEOUT", 0.2)
        with pytest.raises(terminal.TerminalError, match="in use by another"):
            with terminal._session_lock(name):
                pass
        # the terminal operations that take this lock report the same way
        with pytest.raises(terminal.TerminalError, match="in use by another"):
            terminal.close_device_terminal("R1")
    finally:
        holder.kill()
        holder.wait(10)


def test_using_the_lock_never_creates_a_default_data_root(base, monkeypatch):
    home = Path(os.environ["HOME"])
    before = sorted(p.name for p in home.iterdir())
    with session_locks.ProcessLock(session_locks.lock_path("s", "n"), "x"):
        pass
    assert sorted(p.name for p in home.iterdir()) == before
    assert not (home / ".network-lab").exists()

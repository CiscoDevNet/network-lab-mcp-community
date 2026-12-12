# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Session ownership and the context-specific tmux socket (isolated tmux only)."""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import time
from datetime import datetime

import pytest

from network_lab_mcp import execution_context as ec
from network_lab_mcp import terminal

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")


def _create(name):
    terminal._ensure_tmux_environment()
    terminal._create_session(name, ["sleep", "60"])


def _raw_untagged(name):
    terminal._ensure_tmux_environment()
    terminal._run_unguarded(["new-session", "-d", "-s", name, "sleep", "60"])


def _tag_of(name):
    return terminal._run_unguarded(["show-options", "-v", "-t", name, "@nlm_context"], check=False).stdout.strip()


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    try:
        listing = terminal._run_unguarded(["list-sessions", "-F", "#{session_name}"], check=False).stdout.split()
    except terminal.TerminalError:  # a test left the socket unresolved on purpose
        return
    for name in listing:
        if name.startswith("network-lab-"):
            terminal._run_unguarded(["kill-session", "-t", name], check=False)


def test_created_sessions_carry_this_contexts_tag_and_are_usable():
    name = terminal.derive_production_session_name("OWN1")
    _create(name)
    assert _tag_of(name) == ec.current_context().context_id
    assert terminal._session_exists(name)
    assert terminal._pane_state(name) == "running"
    assert name in terminal._list_sessions(terminal.PRODUCTION_PREFIX)
    assert terminal.close_device_terminal("OWN1")["closed"] is True


def test_session_of_another_context_is_never_used_listed_or_closed():
    name = terminal.derive_production_session_name("FOREIGN1")
    _create(name)
    terminal._run_unguarded(["set-option", "-t", name, "@nlm_context", "some-other-context"])
    terminal._forget_ownership(name)
    with pytest.raises(terminal.TerminalError, match="another Network Lab environment"):
        terminal._session_exists(name)
    for operation in (
        lambda: terminal._pane_state(name),
        lambda: terminal._capture_pane(name, 5),
        lambda: terminal._run(["send-keys", "-t", name, "x"]),
        lambda: terminal.close_device_terminal("FOREIGN1"),
        lambda: terminal.read_device("FOREIGN1", 5),
        lambda: terminal.send_to_device("FOREIGN1", "x", None, True),
    ):
        with pytest.raises(terminal.TerminalError):
            operation()
    assert name not in terminal._list_sessions(terminal.PRODUCTION_PREFIX)
    assert "FOREIGN1" not in [s["device"] for s in terminal.list_device_sessions()]
    assert terminal._observe_named_session(name, 10) is None
    assert _tag_of(name) == "some-other-context"  # untouched
    assert terminal._run_unguarded(["has-session", "-t", name], check=False).returncode == 0  # still running


def test_opening_over_a_foreign_session_is_refused_not_replaced():
    name = terminal.derive_validation_session_name("clash")
    _create(name)
    terminal._run_unguarded(["set-option", "-t", name, "@nlm_context", "some-other-context"])
    terminal._forget_ownership(name)
    with pytest.raises(terminal.TerminalError):
        terminal.open_validation_session("clash", ["sleep", "5"])
    assert _tag_of(name) == "some-other-context"


def test_untagged_session_without_proof_is_refused_and_not_modified():
    name = terminal.derive_production_session_name("UNTAGGED1")
    _raw_untagged(name)
    with pytest.raises(terminal.TerminalError, match="no ownership record"):
        terminal._session_exists(name)
    with pytest.raises(terminal.TerminalError):
        terminal.close_device_terminal("UNTAGGED1")
    assert name not in terminal._list_sessions(terminal.PRODUCTION_PREFIX)
    assert _tag_of(name) == ""  # never retagged


def test_untagged_session_is_accepted_when_this_checkouts_transcript_proves_it(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "LOGS_ROOT", tmp_path / "terminal")
    name = terminal.derive_production_session_name("UNTAGGED1")
    _raw_untagged(name)
    created = int(terminal._run_unguarded(["display-message", "-p", "-t", name, "#{session_created}"]).stdout.strip())
    log_dir = tmp_path / "terminal" / "UNTAGGED1"
    log_dir.mkdir(parents=True)
    (log_dir / (datetime.fromtimestamp(created).strftime(terminal._SESSION_START_FORMAT) + ".log")).write_text("x")
    assert terminal._session_exists(name) is True
    assert name in terminal._list_sessions(terminal.PRODUCTION_PREFIX)
    assert _tag_of(name) == ""  # compatibility never rewrites an existing session


def test_unrelated_transcript_does_not_prove_ownership(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "LOGS_ROOT", tmp_path / "terminal")
    name = terminal.derive_production_session_name("UNTAGGED2")
    _raw_untagged(name)
    log_dir = tmp_path / "terminal" / "UNTAGGED2"
    log_dir.mkdir(parents=True)
    (log_dir / "20200101T000000.log").write_text("x")
    with pytest.raises(terminal.TerminalError):
        terminal._session_exists(name)


def test_untagged_sessions_are_never_accepted_outside_a_source_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "LOGS_ROOT", tmp_path / "terminal")
    name = terminal.derive_production_session_name("UNTAGGED3")
    _raw_untagged(name)
    created = int(terminal._run_unguarded(["display-message", "-p", "-t", name, "#{session_created}"]).stdout.strip())
    log_dir = tmp_path / "terminal" / "UNTAGGED3"
    log_dir.mkdir(parents=True)
    (log_dir / (datetime.fromtimestamp(created).strftime(terminal._SESSION_START_FORMAT) + ".log")).write_text("x")
    real = ec.current_context()
    data_root_context = ec.ExecutionContext(**{**real.__dict__, "layout": ec.LAYOUT_DATA_ROOT})
    monkeypatch.setattr(ec, "current_context_or_none", lambda: data_root_context)
    with pytest.raises(terminal.TerminalError):
        terminal._session_exists(name)


def test_same_device_in_two_contexts_never_collides(monkeypatch):
    first = real_socket = terminal.TMUX_SOCKET_NAME
    second = f"{real_socket}-b-{secrets.token_hex(3)}"
    session = terminal.derive_production_session_name("SAMEDEV")
    try:
        _create(session)
        monkeypatch.setattr(terminal, "TMUX_SOCKET_NAME", second)
        # another context: the name is free there, and it builds its own session
        assert terminal._session_exists(session) is False
        _create(session)
        monkeypatch.setattr(ec, "current_context_or_none", ec.current_context_or_none)
        assert terminal.close_device_terminal("SAMEDEV")["closed"] is True
        monkeypatch.setattr(terminal, "TMUX_SOCKET_NAME", first)
        assert terminal._session_exists(session) is True  # the first context's session is untouched
    finally:
        monkeypatch.setattr(terminal, "TMUX_SOCKET_NAME", second)
        subprocess.run(["tmux", "-L", second, "kill-server"], capture_output=True)


def test_unresolved_context_never_falls_back_to_another_socket(monkeypatch):
    monkeypatch.setattr(terminal, "TMUX_SOCKET_NAME", None)
    with pytest.raises(terminal.TerminalError):
        terminal._tmux_base()
    with pytest.raises(terminal.TerminalError):
        terminal._run(["list-sessions"], check=False)


def test_read_only_listing_does_not_create_a_missing_server(monkeypatch):
    name = f"nlm-absent-{os.getpid()}-{secrets.token_hex(3)}"
    monkeypatch.setattr(terminal, "TMUX_SOCKET_NAME", name)
    assert terminal.list_device_sessions() == []
    assert terminal._list_sessions(terminal.PRODUCTION_PREFIX) == []
    probe = subprocess.run(["tmux", "-L", name, "list-sessions"], capture_output=True)
    assert probe.returncode != 0  # no server was started by the listing


def test_concurrent_creation_of_one_session_has_one_owner():
    import threading

    name = terminal.derive_production_session_name("RACE1")
    terminal._ensure_tmux_environment()
    results = []

    def attempt():
        try:
            with terminal._session_lock(name):
                if not terminal._session_exists(name):
                    terminal._create_session(name, ["sleep", "60"])
                    results.append("created")
                else:
                    results.append("reused")
        except terminal.TerminalError as exc:
            results.append(f"error:{exc}")

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("created") == 1 and results.count("reused") == 7
    assert _tag_of(name) == ec.current_context().context_id

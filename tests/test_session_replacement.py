# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""A session that is replaced after its ownership was verified is never the one
acted on (isolated tmux only).

A program that does not take the Network Lab MCP session lock can kill a session
and create another one with the same name at any moment. The operations address
the session they verified by its tmux session id or pane id, which a new session
never reuses, so the replacement is left untouched and the operation stops."""

from __future__ import annotations

import shutil
import time

import pytest

from network_lab_mcp import terminal

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")

FOREIGN_BANNER = "FOREIGN-REPLACEMENT-OUTPUT"


@pytest.fixture(autouse=True)
def _cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "LOGS_ROOT", tmp_path / "logs")
    yield
    for name in terminal._run_unguarded(["list-sessions", "-F", "#{session_name}"], check=False).stdout.split():
        if name.startswith("network-lab-"):
            terminal._run_unguarded(["kill-session", "-t", name], check=False)


def replace_with_foreign_session(name: str) -> None:
    """What a non-cooperating program could do: same name, another owner."""
    terminal._run_unguarded(["kill-session", "-t", name], check=False)
    terminal._run_unguarded(
        ["new-session", "-d", "-s", name, f"echo {FOREIGN_BANNER}; exec cat"], check=True
    )
    terminal._run_unguarded(["set-option", "-t", name, "@nlm_context", "someone-else"])


def foreign_pane_text(name: str) -> str:
    return terminal._run_unguarded(["capture-pane", "-p", "-t", name], check=False).stdout


def wait_for_foreign_banner(name: str) -> None:
    deadline = time.monotonic() + 10
    while FOREIGN_BANNER not in foreign_pane_text(name) and time.monotonic() < deadline:
        time.sleep(0.05)


def test_close_does_not_kill_a_session_that_replaced_the_verified_one(monkeypatch):
    name = terminal.derive_production_session_name("REP1")
    terminal._ensure_tmux_environment()
    terminal._create_session(name, ["sleep", "60"])
    real = terminal._verified_session_id

    def verify_then_replace(session_name):
        session_id = real(session_name)
        replace_with_foreign_session(session_name)
        return session_id

    monkeypatch.setattr(terminal, "_verified_session_id", verify_then_replace)
    assert terminal._close_session(name) is False  # the session that was verified is already gone
    monkeypatch.setattr(terminal, "_verified_session_id", real)
    assert terminal._run_unguarded(["has-session", "-t", name], check=False).returncode == 0  # the replacement survives
    wait_for_foreign_banner(name)
    assert FOREIGN_BANNER in foreign_pane_text(name)
    assert terminal._session_verdict(name) == "foreign"


def test_read_does_not_return_the_content_of_a_replacement(monkeypatch):
    name = terminal.derive_production_session_name("REP2")
    terminal._ensure_tmux_environment()
    terminal._create_session(name, ["sleep", "60"])
    real = terminal._verified_session_id

    def verify_then_replace(session_name):
        session_id = real(session_name)
        replace_with_foreign_session(session_name)
        wait_for_foreign_banner(session_name)
        return session_id

    monkeypatch.setattr(terminal, "_verified_session_id", verify_then_replace)
    with pytest.raises(terminal.TerminalError) as caught:
        terminal._capture_pane(name, 50)
    assert FOREIGN_BANNER not in str(caught.value)


def test_send_never_types_into_a_replacement(monkeypatch):
    name = terminal.derive_production_session_name("REP3")
    terminal._ensure_managed_session(name, ["bash", "--noprofile", "--norc"], log_device_name="REP3")
    deadline = time.monotonic() + 10
    while terminal._pane_state(name) != "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    real = terminal._send_target

    def target_then_replace(session_name):
        pane = real(session_name)
        replace_with_foreign_session(session_name)
        wait_for_foreign_banner(session_name)
        return pane

    monkeypatch.setattr(terminal, "_send_target", target_then_replace)
    with pytest.raises(terminal.TerminalError):
        terminal.send_to_device("REP3", "PROBE-TEXT-FOR-REPLACEMENT", None, True)
    time.sleep(0.3)
    assert "PROBE-TEXT-FOR-REPLACEMENT" not in foreign_pane_text(name)


def test_a_replacement_present_before_the_operation_is_refused_untouched():
    name = terminal.derive_production_session_name("REP4")
    terminal._ensure_tmux_environment()
    replace_with_foreign_session(name)
    wait_for_foreign_banner(name)
    with pytest.raises(terminal.TerminalError, match="another Network Lab environment"):
        terminal._close_session(name)
    with pytest.raises(terminal.TerminalError, match="another Network Lab environment"):
        terminal.send_to_device("REP4", "x", None, True)
    assert terminal._run_unguarded(["has-session", "-t", name], check=False).returncode == 0
    assert "x" not in foreign_pane_text(name).replace(FOREIGN_BANNER, "")


def test_ownership_is_confirmed_and_the_action_taken_only_while_the_session_lock_is_held(monkeypatch):
    """Order of operations: lock first, then the ownership check, then the action."""
    name = terminal.derive_production_session_name("REP5")
    terminal._ensure_managed_session(name, ["bash", "--noprofile", "--norc"], log_device_name="REP5")
    deadline = time.monotonic() + 10
    while terminal._pane_state(name) != "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    lock = terminal._session_lock(name)
    unlocked_checks, unlocked_actions = [], []
    real_identity, real_run = terminal._session_identity, terminal._run

    def identity(session_name):
        if session_name == name and not lock.locked():
            unlocked_checks.append(session_name)
        return real_identity(session_name)

    def run(args, **kw):
        if args and args[0] in ("kill-session", "send-keys", "capture-pane") and not lock.locked():
            unlocked_actions.append(args[0])
        return real_run(args, **kw)

    monkeypatch.setattr(terminal, "_session_identity", identity)
    monkeypatch.setattr(terminal, "_run", run)
    terminal.send_to_device("REP5", "echo hi", None, True)
    terminal.read_device("REP5", 10)
    assert terminal.close_device_terminal("REP5")["closed"] is True
    assert unlocked_checks == [] and unlocked_actions == []

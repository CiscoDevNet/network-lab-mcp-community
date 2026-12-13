# SPDX-License-Identifier: Apache-2.0
"""Session lifecycle when the dedicated tmux server comes and goes.

The server exits when its last session is closed (exit-empty) and is started
again by the next open. These tests pin the properties that must hold across
that: a failing device never disturbs concurrently opened devices, and
a cleanup that refers to a session of an earlier server never reaches a session
of the current one even when tmux hands out the same `$N` id again."""

from __future__ import annotations

import logging
import threading
import time

import pytest

from network_lab_mcp import terminal

LONG_LIVED = ["bash", "-c", "echo UP; sleep 60"]
FAILS_AT_ONCE = ["false"]


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "LOGS_ROOT", tmp_path / "logs" / "terminal")
    monkeypatch.setattr(terminal, "_authenticate_managed_session", lambda *a, **k: None)
    yield
    for session in terminal.list_device_sessions():
        terminal.close_device_terminal(session["device"])


def _commands(monkeypatch, by_device):
    monkeypatch.setattr(
        terminal, "_build_transport_command", lambda config, **kw: ("ssh", by_device[config["address_name"]])
    )


def _config(name):
    return {"transport": "ssh", "address": "192.0.2.10", "address_name": name}


def _server_gone(timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not terminal._server_has_any_session():
            return True
        time.sleep(0.02)
    return False


def _pane_alive(device):
    return terminal._pane_state(terminal.derive_production_session_name(device)) == "running"


def _residual_buffers():
    result = terminal._run(["list-buffers", "-F", "#{buffer_name}"], check=False)
    return [name for name in result.stdout.split() if name.startswith("nlm-")] if result.returncode == 0 else []


def test_failing_device_never_disturbs_concurrent_devices(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    _commands(monkeypatch, {"SWA": LONG_LIVED, "SWB": LONG_LIVED, "SWC": FAILS_AT_ONCE})
    for _ in range(6):
        # each round starts from a server that does not exist (this is the suite's disposable test socket;
        # whatever an earlier test left behind must not decide whether the server is empty)
        terminal._run_unguarded(["kill-server"], check=False)
        assert _server_gone()
        barrier, results = threading.Barrier(3), {}

        def open_device(name):
            barrier.wait()
            try:
                results[name] = terminal.open_device_terminal(name, _config(name))
            except terminal.TerminalError as exc:
                results[name] = exc

        threads = [threading.Thread(target=open_device, args=(n,)) for n in ("SWA", "SWB", "SWC")]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        assert not any(t.is_alive() for t in threads)

        assert isinstance(results["SWA"], dict) and isinstance(results["SWB"], dict), results
        assert isinstance(results["SWC"], terminal.TerminalError) and "connection ended" in str(results["SWC"])
        # the failed device stays as an ended session whose final output can be read; the others keep running
        listed = {s["device"]: s for s in terminal.list_device_sessions()}
        assert set(listed) == {"SWA", "SWB", "SWC"}
        assert _pane_alive("SWA") and _pane_alive("SWB") and not _pane_alive("SWC")
        assert _residual_buffers() == []
        for name in ("SWA", "SWB", "SWC"):
            assert terminal.close_device_terminal(name)["closed"] is True
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_cleanup_for_a_session_of_an_earlier_server_never_reaches_the_current_one(monkeypatch):
    _commands(monkeypatch, {"OLD": LONG_LIVED, "NEW": LONG_LIVED})
    terminal.open_device_terminal("OLD", _config("OLD"))
    old_id = terminal._verified_session_id(terminal.derive_production_session_name("OLD"))

    terminal._run_unguarded(["kill-server"], check=False)  # the server goes away with every session
    assert _server_gone()

    terminal.open_device_terminal("NEW", _config("NEW"))  # a new server, new sessions
    new_name = terminal.derive_production_session_name("NEW")
    new_id = terminal._verified_session_id(new_name)
    # tmux numbers sessions per server: the first session of a new server may well reuse the old id
    assert old_id is not None and new_id is not None

    assert terminal.close_device_terminal("OLD")["closed"] is False  # nothing of "OLD" exists any more
    assert terminal._verified_session_id(new_name) == new_id
    assert {s["device"] for s in terminal.list_device_sessions()} == {"NEW"}

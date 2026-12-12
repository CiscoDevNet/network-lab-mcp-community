# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""The device IDs offered by `terminal monitor` completion come from one tmux
query, whatever the number of sessions, and never include another
environment's sessions."""

from __future__ import annotations

import subprocess

import pytest

from network_lab_mcp import terminal


@pytest.fixture
def sessions():
    created = []

    def make(name, tag=None):
        terminal._create_session(name, ["cat"])
        if tag is not None:
            terminal._run_unguarded(["set-option", "-t", name, terminal._OPT_OWNER, tag])
        created.append(name)

    yield make
    for name in created:
        terminal._run_unguarded(["kill-session", "-t", name], check=False)


def count_tmux_calls(monkeypatch):
    calls = []
    real = subprocess.run

    def counting(args, *a, **k):
        if isinstance(args, (list, tuple)) and args and str(args[0]).endswith("tmux"):
            calls.append(list(args))
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", counting)
    return calls


def test_one_tmux_query_for_any_number_of_sessions(monkeypatch, sessions):
    for i in range(12):
        sessions(terminal.derive_production_session_name(f"P{i}"))
    sessions(terminal.derive_discovery_session_name("DISC1"))
    calls = count_tmux_calls(monkeypatch)
    ids = terminal.list_monitor_candidate_device_ids()
    assert sorted(ids) == sorted([f"P{i}" for i in range(12)] + ["DISC1"])
    assert len([c for c in calls if "list-sessions" in c]) == 1
    assert len(calls) == 1


def test_foreign_and_unverified_sessions_are_not_offered(sessions):
    sessions(terminal.derive_production_session_name("MINE"))
    sessions(terminal.derive_production_session_name("OTHER"), tag="ffffffffffff")
    # an untagged session that no log of this environment accounts for
    terminal._run_unguarded(["new-session", "-d", "-s", terminal.derive_production_session_name("RAW"), "cat"])
    try:
        assert terminal.list_monitor_candidate_device_ids() == ["MINE"]
    finally:
        terminal._run_unguarded(["kill-session", "-t", terminal.derive_production_session_name("RAW")], check=False)


def test_no_server_means_no_sessions_and_starts_nothing():
    assert terminal.list_monitor_candidate_device_ids() == []

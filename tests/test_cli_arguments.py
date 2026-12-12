# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Command-line arguments of `network-lab`, and the read-only doctor."""

from __future__ import annotations

import os
import stat

import pytest

import network_lab_mcp
from network_lab_mcp import diagnostics
from network_lab_mcp import execution_context as ec
from network_lab_mcp import initialization
from network_lab_mcp.cli import main as climain


@pytest.fixture
def untouched_home(tmp_path, monkeypatch):
    """A home and data root that must stay exactly as they are."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(ec.ENV_HOME, str(tmp_path / "env"))

    def listing():
        return sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))

    return listing


def forbid_start(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the interactive CLI or initialization must not start")

    monkeypatch.setattr(climain, "run", boom)
    monkeypatch.setattr(initialization, "prepare_for_start", boom)


def test_help_prints_usage_and_starts_nothing(monkeypatch, capsys, untouched_home):
    forbid_start(monkeypatch)
    before = untouched_home()
    assert climain.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "usage: network-lab" in out and "doctor" in out and "--version" in out
    assert untouched_home() == before


def test_version_prints_the_package_version(monkeypatch, capsys, untouched_home):
    forbid_start(monkeypatch)
    before = untouched_home()
    assert climain.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"Network Lab MCP {network_lab_mcp.__version__}"
    assert untouched_home() == before


@pytest.mark.parametrize("args", [["init"], ["--tenant", "a"], ["--lab", "x"], ["--workspace", "w"], ["--read-only"], ["--help", "extra"], ["doctor", "extra"], ["-h"], [""]])
def test_unknown_arguments_are_an_error(monkeypatch, capsys, args):
    forbid_start(monkeypatch)
    assert climain.main(args) == 2
    captured = capsys.readouterr()
    assert "unrecognized arguments" in captured.err and captured.out == ""


def test_no_arguments_prepares_the_environment_then_runs_the_cli(monkeypatch):
    calls = []
    monkeypatch.setattr(initialization, "prepare_for_start", lambda: calls.append("prepare"))
    monkeypatch.setattr(climain, "run", lambda: calls.append("run"))
    assert climain.main([]) == 0
    assert calls == ["prepare", "run"]


def test_initialization_failure_stops_before_the_cli_starts(monkeypatch, capsys):
    def refuse():
        raise initialization.InitializationError("refused for a reason")

    ran = []
    monkeypatch.setattr(initialization, "prepare_for_start", refuse)
    monkeypatch.setattr(climain, "run", lambda: ran.append(1))
    assert climain.main([]) == 1
    assert "refused for a reason" in capsys.readouterr().err and not ran


def test_doctor_on_an_uninitialized_environment_creates_nothing(monkeypatch, capsys, untouched_home):
    forbid_start(monkeypatch)
    before = untouched_home()
    code = climain.main(["doctor"])
    out = capsys.readouterr().out
    assert code == 0
    assert "does not exist yet" in out
    assert "[NOT_TESTED" in out and "MCP protocol" in out
    assert untouched_home() == before  # no data root, manifest, lock or home file


def test_doctor_reports_failure_for_an_unusable_environment(monkeypatch, capsys, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env_root = tmp_path / "env"
    env_root.mkdir()
    (env_root / "stray.txt").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(ec.ENV_HOME, str(env_root))
    assert diagnostics.run_doctor() == 1
    assert "[FAIL" in capsys.readouterr().out
    assert sorted(p.name for p in env_root.iterdir()) == ["stray.txt"]


def test_doctor_with_invalid_explicit_context_fails_without_fallback(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv(ec.ENV_HOME, "relative/path")
    assert diagnostics.run_doctor() == 1
    out = capsys.readouterr().out
    assert "absolute" in out


def test_doctor_warns_about_loose_private_permissions_and_changes_nothing(monkeypatch, capsys, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env_root = tmp_path / "env"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(ec.ENV_HOME, str(env_root))
    context = ec.resolve_context()
    initialization.initialize_data_root(context)
    loose = context.lab_root / "access-info" / "sample_lab.yaml"
    loose.write_text(loose.read_text() + "# locally edited\n")  # an edited definition is private
    loose.chmod(0o644)
    assert diagnostics.run_doctor() == 0
    out = capsys.readouterr().out
    assert "readable by other users" in out
    assert stat.S_IMODE(loose.stat().st_mode) == 0o644


def test_doctor_never_prints_credentials(monkeypatch, capsys, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(ec.ENV_HOME, str(tmp_path / "env"))
    context = ec.resolve_context()
    initialization.initialize_data_root(context)
    secret = "CANARY-PASSWORD-9f3a"
    (context.lab_root / "access-info" / "extra.yaml").write_text(f"devices:\n  r1:\n    password: {secret}\n")
    diagnostics.run_doctor()
    assert secret not in capsys.readouterr().out


def test_doctor_entry_point_conflict_is_reported(monkeypatch, capsys, tmp_path):
    other_bin = tmp_path / "otherbin"
    other_bin.mkdir()
    fake = other_bin / "network-lab"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{other_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(diagnostics, "_own_entry_points", lambda: {"network-lab": "/somewhere/else/network-lab"})
    checks = diagnostics._check_entry_points()
    shadow = [c for c in checks if c.name == "PATH: network-lab"][0]
    assert shadow.status == diagnostics.WARN and str(fake) in shadow.detail

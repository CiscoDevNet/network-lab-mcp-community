# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Execution context resolution: explicit, Source Checkout and default data root."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from network_lab_mcp import execution_context as ec


class FakeDistribution:
    def __init__(self, direct_url=None):
        self._direct_url = direct_url

    def read_text(self, name):
        assert name == "direct_url.json"
        return self._direct_url


def make_checkout(root: Path) -> Path:
    package = root / "src" / "network_lab_mcp"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (root / "pyproject.toml").write_text('[project]\nname = "network-lab-mcp"\n')
    (root / "lab").mkdir()
    return package


def editable_record(root: Path) -> str:
    return json.dumps({"url": root.resolve().as_uri(), "dir_info": {"editable": True}})


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


def resolve(env, package_dir, distribution):
    return ec.resolve_context(environ=env, package_dir=package_dir, distribution=distribution)


def test_checkout_context_keeps_existing_layout_and_socket(tmp_path, home):
    package = make_checkout(tmp_path / "repo")
    dist = FakeDistribution(editable_record(tmp_path / "repo"))
    context = resolve({"HOME": str(home)}, package, dist)
    root = (tmp_path / "repo").resolve()
    assert context.installation_mode == ec.MODE_SOURCE_CHECKOUT
    assert context.resolution_source == ec.SOURCE_SOURCE_CHECKOUT
    assert context.data_root == root
    assert context.lab_root == root / "lab"
    assert context.state_root == root / "logs"
    assert context.tmux_socket == "network-lab-mcp"
    assert context.terminal_logs_root == root / "logs" / "terminal"
    assert context.recording_state_root == root / "logs" / "recording"
    assert context.host_key_event_log == root / "logs" / "hostkey-tofu.log"


def test_package_install_uses_default_data_root(tmp_path, home):
    package = tmp_path / "site-packages" / "network_lab_mcp"
    package.mkdir(parents=True)
    dist = FakeDistribution(json.dumps({"url": "file:///wheel", "dir_info": {}}))
    context = resolve({"HOME": str(home)}, package, dist)
    assert context.installation_mode == ec.MODE_PACKAGE_INSTALLED
    assert context.resolution_source == ec.SOURCE_DEFAULT_DATA_ROOT
    assert context.data_root == (home / ".network-lab").resolve()
    assert context.lab_root == context.data_root / "lab"
    assert context.state_root == context.data_root / "state"
    assert context.tmux_socket.startswith("network-lab-mcp-")
    assert context.tmux_socket != "network-lab-mcp"


def test_resolution_creates_nothing(tmp_path, home):
    package = tmp_path / "site-packages" / "network_lab_mcp"
    package.mkdir(parents=True)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    resolve({"HOME": str(home)}, package, FakeDistribution(None))
    resolve({"HOME": str(home), ec.ENV_HOME: str(tmp_path / "new-env")}, package, FakeDistribution(None))
    assert sorted(p.name for p in tmp_path.rglob("*")) == before


def test_explicit_wins_over_checkout_and_gets_its_own_namespace(tmp_path, home):
    package = make_checkout(tmp_path / "repo")
    dist = FakeDistribution(editable_record(tmp_path / "repo"))
    explicit = tmp_path / "elsewhere"
    context = resolve({"HOME": str(home), ec.ENV_HOME: str(explicit)}, package, dist)
    assert context.resolution_source == ec.SOURCE_EXPLICIT
    assert context.installation_mode == ec.MODE_SOURCE_CHECKOUT
    assert context.layout == ec.LAYOUT_DATA_ROOT
    assert context.data_root == explicit.resolve()
    assert context.tmux_socket != "network-lab-mcp"


@pytest.mark.parametrize("value", ["", "   ", "relative/dir", "./here", "bad\0path"])
def test_invalid_explicit_value_is_an_error_without_fallback(tmp_path, home, value):
    package = tmp_path / "site-packages" / "network_lab_mcp"
    package.mkdir(parents=True)
    with pytest.raises(ec.ContextResolutionError):
        resolve({"HOME": str(home), ec.ENV_HOME: value}, package, FakeDistribution(None))


def test_explicit_path_that_is_a_file_is_an_error(tmp_path, home):
    package = tmp_path / "site-packages" / "network_lab_mcp"
    package.mkdir(parents=True)
    afile = tmp_path / "afile"
    afile.write_text("x")
    with pytest.raises(ec.ContextResolutionError, match="not a directory"):
        resolve({"HOME": str(home), ec.ENV_HOME: str(afile)}, package, FakeDistribution(None))


def test_explicit_path_naming_the_checkout_itself_is_refused(tmp_path, home):
    package = make_checkout(tmp_path / "repo")
    dist = FakeDistribution(editable_record(tmp_path / "repo"))
    with pytest.raises(ec.ContextResolutionError, match="source checkout"):
        resolve({"HOME": str(home), ec.ENV_HOME: str(tmp_path / "repo")}, package, dist)


def test_explicit_path_with_checkout_layout_is_refused(tmp_path, home):
    package = tmp_path / "site-packages" / "network_lab_mcp"
    package.mkdir(parents=True)
    layout = tmp_path / "old-layout"
    (layout / "lab").mkdir(parents=True)
    (layout / "logs").mkdir()
    with pytest.raises(ec.ContextResolutionError, match="layout"):
        resolve({"HOME": str(home), ec.ENV_HOME: str(layout)}, package, FakeDistribution(None))


def test_same_directory_through_symlink_is_one_context(tmp_path, home):
    package = tmp_path / "site-packages" / "network_lab_mcp"
    package.mkdir(parents=True)
    real = tmp_path / "real-env"
    real.mkdir()
    link = tmp_path / "link-env"
    link.symlink_to(real)
    a = resolve({"HOME": str(home), ec.ENV_HOME: str(real)}, package, FakeDistribution(None))
    b = resolve({"HOME": str(home), ec.ENV_HOME: str(link)}, package, FakeDistribution(None))
    c = resolve({"HOME": str(home), ec.ENV_HOME: str(tmp_path / "real-env" / ".." / "real-env")}, package, FakeDistribution(None))
    assert a.context_id == b.context_id == c.context_id
    assert a.tmux_socket == b.tmux_socket == c.tmux_socket
    other = tmp_path / "other-env"
    d = resolve({"HOME": str(home), ec.ENV_HOME: str(other)}, package, FakeDistribution(None))
    assert d.tmux_socket != a.tmux_socket


def test_socket_name_is_short_and_free_of_the_path(tmp_path, home):
    package = tmp_path / "site-packages" / "network_lab_mcp"
    package.mkdir(parents=True)
    secret_dir = tmp_path / "customer-acme-secret"
    context = resolve({"HOME": str(home), ec.ENV_HOME: str(secret_dir)}, package, FakeDistribution(None))
    assert "acme" not in context.tmux_socket and "customer" not in context.tmux_socket
    assert len(context.tmux_socket) < 40


def test_editable_record_must_match_the_running_package(tmp_path, home):
    package = make_checkout(tmp_path / "repo")
    other = tmp_path / "other"
    make_checkout(other)
    dist = FakeDistribution(editable_record(other))
    with pytest.raises(ec.ContextResolutionError, match="running package"):
        resolve({"HOME": str(home)}, package, dist)


def test_editable_record_pointing_at_a_non_checkout_is_an_error(tmp_path, home):
    package = make_checkout(tmp_path / "repo")
    stray = tmp_path / "stray"
    stray.mkdir()
    with pytest.raises(ec.ContextResolutionError, match="not a Network Lab MCP checkout"):
        resolve({"HOME": str(home)}, package, FakeDistribution(editable_record(stray)))


@pytest.mark.parametrize("raw", ["{not json", "[]", json.dumps({"dir_info": {"editable": True}}), json.dumps({"url": "https://x/y", "dir_info": {"editable": True}})])
def test_corrupt_installation_record_stops_instead_of_guessing(tmp_path, home, raw):
    package = make_checkout(tmp_path / "repo")
    with pytest.raises(ec.ContextResolutionError):
        resolve({"HOME": str(home)}, package, FakeDistribution(raw))


def test_not_installed_source_tree_is_a_checkout(tmp_path, monkeypatch):
    package = make_checkout(tmp_path / "repo")

    def not_found(name):
        raise ec.importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(ec.importlib_metadata, "distribution", not_found)
    installation = ec.detect_installation(package)
    assert installation.mode == ec.MODE_SOURCE_CHECKOUT
    assert installation.metadata_state == ec.METADATA_MISSING_CHECKOUT_LAYOUT


def test_not_installed_and_not_a_source_tree_is_a_package(tmp_path, monkeypatch):
    package = tmp_path / "somewhere" / "network_lab_mcp"
    package.mkdir(parents=True)

    def not_found(name):
        raise ec.importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(ec.importlib_metadata, "distribution", not_found)
    installation = ec.detect_installation(package)
    assert installation.mode == ec.MODE_PACKAGE_INSTALLED
    assert installation.metadata_state == ec.METADATA_MISSING


def test_non_editable_install_inside_a_checkout_directory_is_not_switched(tmp_path, home):
    """The working directory never selects a context: a regular installation
    stays a package installation even when a checkout exists nearby."""
    make_checkout(tmp_path / "repo")
    site = tmp_path / "venv" / "lib" / "site-packages" / "network_lab_mcp"
    site.mkdir(parents=True)
    old = os.getcwd()
    os.chdir(tmp_path / "repo")
    try:
        context = resolve({"HOME": str(home)}, site, FakeDistribution(json.dumps({"url": "file:///w", "dir_info": {}})))
    finally:
        os.chdir(old)
    assert context.installation_mode == ec.MODE_PACKAGE_INSTALLED
    assert context.data_root == (home / ".network-lab").resolve()


def test_build_metadata_inside_the_source_tree_is_not_an_installation_record(tmp_path):
    """A *.egg-info inside the tree being run (e.g. PYTHONPATH=src) has no
    direct_url.json; it must not turn the checkout into a package install."""
    package = make_checkout(tmp_path / "repo")
    egg = tmp_path / "repo" / "src" / "network_lab_mcp.egg-info"
    egg.mkdir()

    class InTree(FakeDistribution):
        _path = egg

    assert ec.detect_installation(package, InTree(None)).mode == ec.MODE_SOURCE_CHECKOUT
    elsewhere = tmp_path / "venv" / "site-packages" / "network_lab_mcp-0.0.dist-info"
    elsewhere.mkdir(parents=True)

    class Installed(FakeDistribution):
        _path = elsewhere

    assert ec.detect_installation(package, Installed(None)).mode == ec.MODE_PACKAGE_INSTALLED


def test_current_context_of_this_test_run_is_the_checkout():
    context = ec.current_context()
    assert context.layout == ec.LAYOUT_SOURCE_CHECKOUT
    assert context.tmux_socket == "network-lab-mcp"


def test_unresolvable_context_is_reported_not_substituted(monkeypatch):
    ec.reset_context_for_testing(None)
    monkeypatch.setenv(ec.ENV_HOME, "relative")
    try:
        assert ec.current_context_or_none() is None
        with pytest.raises(ec.ContextResolutionError):
            ec.current_context()
    finally:
        monkeypatch.delenv(ec.ENV_HOME)
        ec.reset_context_for_testing(None)
        ec.current_context()

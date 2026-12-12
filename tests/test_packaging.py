# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Packaging declarations and the public default resources."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import network_lab_mcp
from network_lab_mcp import execution_context, resources

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
DEFAULTS_DIR = ROOT / "src" / "network_lab_mcp" / "defaults"

needs_checkout = pytest.mark.skipif(
    execution_context.current_context_or_none() is None
    or execution_context.current_context().layout != execution_context.LAYOUT_SOURCE_CHECKOUT,
    reason="compares the packaged defaults with the repository's lab/ files",
)


@needs_checkout
@pytest.mark.parametrize("item", resources.PUBLIC_DEFAULTS, ids=lambda i: i.lab_path)
def test_packaged_default_matches_the_tracked_lab_file(item):
    tracked = ROOT / "lab" / item.lab_path
    assert tracked.read_bytes() == resources.default_bytes(item.package_file), (
        f"src/network_lab_mcp/defaults/{item.package_file} differs from lab/{item.lab_path}; "
        f"copy one over the other so the two stay identical"
    )


def test_defaults_directory_holds_exactly_the_allowlist():
    names = sorted(p.name for p in DEFAULTS_DIR.iterdir() if p.name != "__pycache__")
    assert names == sorted(["__init__.py", *(i.package_file for i in resources.PUBLIC_DEFAULTS)])


def test_package_data_is_an_explicit_allowlist_without_globs():
    block = re.search(r'"network_lab_mcp\.defaults"\s*=\s*\[(.*?)\]', PYPROJECT, re.S)
    assert block, "package-data for the defaults package is missing"
    listed = re.findall(r'"([^"]+)"', block.group(1))
    assert sorted(listed) == sorted(i.package_file for i in resources.PUBLIC_DEFAULTS)
    assert not any("*" in name for name in listed)
    assert "[tool.setuptools.package-data]" in PYPROJECT
    assert "include-package-data" not in PYPROJECT


def test_console_scripts_are_declared():
    assert 'network-lab = "network_lab_mcp.cli.main:main"' in PYPROJECT
    assert 'network-lab-mcp = "network_lab_mcp.mcp_server:main"' in PYPROJECT


def test_python_floor_is_unchanged():
    assert 'requires-python = ">=3.10"' in PYPROJECT


def test_source_distribution_manifest_excludes_user_data():
    manifest = (ROOT / "MANIFEST.in").read_text()
    for excluded in ("prune lab", "prune logs", "prune tests", "prune .venv"):
        assert excluded in manifest


def test_installed_version_matches_pyproject():
    declared = re.search(r'^version = "([^"]+)"', PYPROJECT, re.M).group(1)
    assert network_lab_mcp.__version__ in (declared, "unavailable")


def test_seeded_defaults_do_not_include_program_resources():
    seeded = {i.lab_path for i in resources.seeded_defaults()}
    assert "principles.yaml" not in seeded and "settings.example.yaml" not in seeded
    assert resources.find_default("topologies/sample_lab.yaml") is not None


def test_every_seeded_definition_directory_is_a_known_lab_directory():
    for item in resources.seeded_defaults():
        assert item.lab_path.split("/")[0] in resources.LAB_DIRECTORIES

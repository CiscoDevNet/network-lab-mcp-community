# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Private access-info is written owner-only; nothing else is re-permissioned."""

from __future__ import annotations

import os
import stat

import pytest

from network_lab_mcp import lab

DATA = {"devices": {"r1": {"address": "192.0.2.10", "transport": "ssh", "username": "u", "password": "CANARY"}}}


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def lab_root(tmp_path):
    root = tmp_path / "lab"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def permissive_umask():
    old = os.umask(0o022)
    yield
    os.umask(old)


def test_new_access_info_is_created_0600_in_a_0700_directory(lab_root):
    lab.write_access_info("mine", DATA, lab_root)
    assert mode(lab_root / "access-info" / "mine.yaml") == 0o600
    assert mode(lab_root / "access-info") == 0o700


def test_explicit_commit_tightens_an_existing_loose_file(lab_root):
    lab.write_access_info("mine", DATA, lab_root)
    path = lab_root / "access-info" / "mine.yaml"
    path.chmod(0o644)
    lab.write_access_info("mine", DATA, lab_root)
    assert mode(path) == 0o600


def test_leftover_temporary_file_does_not_weaken_the_result(lab_root):
    lab.write_access_info("mine", DATA, lab_root)
    tmp = lab_root / "access-info" / "mine.yaml.tmp"
    tmp.write_text("old")
    tmp.chmod(0o666)
    lab.write_access_info("mine", DATA, lab_root)
    assert mode(lab_root / "access-info" / "mine.yaml") == 0o600
    assert not tmp.exists()


def test_other_definitions_do_not_touch_access_info_permissions(lab_root):
    lab.write_access_info("mine", DATA, lab_root)
    path = lab_root / "access-info" / "mine.yaml"
    path.chmod(0o644)
    lab.write_scenario("s", {"name": "s", "description": "d", "goal": "g", "steps": []}, lab_root)
    lab.write_settings({"active_topology": "t"}, lab_root)
    assert mode(path) == 0o644


def test_reading_and_loading_never_change_permissions(lab_root):
    lab.write_access_info("mine", DATA, lab_root)
    path = lab_root / "access-info" / "mine.yaml"
    path.chmod(0o644)
    lab.load_access_info("mine", lab_root)
    lab.list_access_info_names(lab_root)
    assert mode(path) == 0o644


def test_private_write_does_not_follow_a_symlinked_temporary_file(lab_root, tmp_path):
    lab.write_access_info("mine", DATA, lab_root)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    (lab_root / "access-info" / "mine.yaml.tmp").symlink_to(victim)
    with pytest.raises(OSError):
        lab.write_access_info("mine", DATA, lab_root)
    assert victim.read_text() == "precious"

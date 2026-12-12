# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Initialization of new environments and protection of existing ones."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from network_lab_mcp import execution_context as ec
from network_lab_mcp import initialization as init
from network_lab_mcp import resources


def data_context(tmp_path: Path, name: str = "env") -> ec.ExecutionContext:
    package = tmp_path / "site-packages" / "network_lab_mcp"
    package.mkdir(parents=True, exist_ok=True)

    class Dist:
        def read_text(self, _):
            return None

    return ec.resolve_context(
        environ={"HOME": str(tmp_path / "home"), ec.ENV_HOME: str(tmp_path / name)}, package_dir=package, distribution=Dist()
    )


def checkout_context(root: Path) -> ec.ExecutionContext:
    return ec.ExecutionContext(
        context_id=ec.compute_context_id(root),
        installation_mode=ec.MODE_SOURCE_CHECKOUT,
        resolution_source=ec.SOURCE_SOURCE_CHECKOUT,
        layout=ec.LAYOUT_SOURCE_CHECKOUT,
        program_root=root,
        data_root=root,
        lab_root=root / "lab",
        state_root=root / "logs",
        tmux_socket="network-lab-mcp",
    )


def make_checkout_tree(root: Path, samples: bool = True) -> Path:
    (root / "lab").mkdir(parents=True)
    if samples:
        for item in resources.seeded_defaults():
            target = root / "lab" / item.lab_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(resources.default_bytes(item.package_file))
    return root


def snapshot(root: Path) -> dict:
    result = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_file():
            result[rel] = (hashlib.sha256(path.read_bytes()).hexdigest(), stat.S_IMODE(path.stat().st_mode))
        else:
            result[rel] = ("dir", stat.S_IMODE(path.stat().st_mode))
    return result


@pytest.fixture
def tmp_home(tmp_path):
    (tmp_path / "home").mkdir()
    return tmp_path


# ---- data root --------------------------------------------------------------


def test_new_data_root_is_created_completely_and_privately(tmp_home):
    context = data_context(tmp_home)
    result = init.initialize_data_root(context)
    root = context.data_root
    assert result.action == "created"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    for directory in ("lab", "state", "lab/access-info", "lab/topologies", "lab/scenarios", "lab/references"):
        assert stat.S_IMODE((root / directory).stat().st_mode) == 0o700
    for rel in ("lab/settings.yaml", "lab/topologies/sample_lab.yaml", "lab/access-info/sample_lab.yaml", "init-manifest.json"):
        assert stat.S_IMODE((root / rel).stat().st_mode) == 0o600
    settings = yaml.safe_load((root / "lab" / "settings.yaml").read_text())
    assert settings["active_topology"] == "sample_lab"
    assert settings["active_scenario"] == "getting_started"
    assert settings["active_references"] == ["cisco_platform_guidance"]
    assert "active_access_info" not in settings
    manifest = json.loads((root / "init-manifest.json").read_text())
    assert manifest["kind"] == init.MANIFEST_KIND and manifest["schema"] == init.MANIFEST_SCHEMA
    assert init.inspect_environment(context).state == init.STATE_INITIALIZED
    # no staging directory or private file is left behind besides the lock
    assert sorted(p.name for p in root.parent.iterdir() if p != root and p.name not in ("home", "site-packages")) == [f".{root.name}.init.lock"]


def test_seeded_files_are_the_packaged_public_defaults(tmp_home):
    context = data_context(tmp_home)
    init.initialize_data_root(context)
    for item in resources.seeded_defaults():
        assert (context.lab_root / item.lab_path).read_bytes() == resources.default_bytes(item.package_file)
    assert not (context.lab_root / "principles.yaml").exists()  # a program resource, not user data


def test_initialization_is_idempotent_and_changes_nothing(tmp_home):
    context = data_context(tmp_home)
    init.initialize_data_root(context)
    before = snapshot(context.data_root)
    result = init.initialize_data_root(context)
    assert result.action == "already_initialized"
    assert snapshot(context.data_root) == before


def test_deleted_sample_is_not_restored(tmp_home):
    context = data_context(tmp_home)
    init.initialize_data_root(context)
    (context.lab_root / "scenarios" / "getting_started.yaml").unlink()
    before = snapshot(context.data_root)
    assert init.initialize_data_root(context).action == "already_initialized"
    assert snapshot(context.data_root) == before


def test_existing_empty_directory_is_not_initialized(tmp_home):
    context = data_context(tmp_home)
    context.data_root.mkdir()
    with pytest.raises(init.InitializationError, match="empty"):
        init.initialize_data_root(context)
    assert list(context.data_root.iterdir()) == []


def test_existing_directory_with_content_but_no_settings_is_left_alone(tmp_home):
    context = data_context(tmp_home)
    (context.data_root / "lab" / "topologies").mkdir(parents=True)
    (context.data_root / "lab" / "topologies" / "mine.yaml").write_text("devices: {}\n")
    before = snapshot(context.data_root)
    with pytest.raises(init.InitializationError, match="settings.yaml"):
        init.initialize_data_root(context)
    assert snapshot(context.data_root) == before


def test_existing_settings_without_manifest_is_an_existing_environment(tmp_home):
    context = data_context(tmp_home)
    (context.data_root / "lab").mkdir(parents=True)
    (context.data_root / "lab" / "settings.yaml").write_text("active_topology: mine\n")
    before = snapshot(context.data_root)
    result = init.initialize_data_root(context)
    assert result.state == init.STATE_EXISTING
    assert snapshot(context.data_root) == before


@pytest.mark.parametrize("content", [": : not yaml :\n  - [", ""])
def test_invalid_settings_are_never_repaired(tmp_home, content):
    context = data_context(tmp_home)
    init.initialize_data_root(context)
    settings = context.lab_root / "settings.yaml"
    settings.write_text(content)
    before = snapshot(context.data_root)
    init.initialize_data_root(context)
    assert snapshot(context.data_root) == before


def test_unreadable_settings_are_never_replaced(tmp_home):
    context = data_context(tmp_home)
    init.initialize_data_root(context)
    settings = context.lab_root / "settings.yaml"
    settings.chmod(0o000)
    try:
        init.initialize_data_root(context)
        assert settings.exists()
    finally:
        settings.chmod(0o600)


def test_settings_missing_after_initialization_is_not_regenerated(tmp_home):
    context = data_context(tmp_home)
    init.initialize_data_root(context)
    (context.lab_root / "settings.yaml").unlink()
    with pytest.raises(init.InitializationError, match="not recreated"):
        init.initialize_data_root(context)
    assert not (context.lab_root / "settings.yaml").exists()


def test_invalid_manifest_stops_without_changes(tmp_home):
    context = data_context(tmp_home)
    init.initialize_data_root(context)
    (context.data_root / init.MANIFEST_NAME).write_text("{broken")
    before = snapshot(context.data_root)
    with pytest.raises(init.InitializationError, match="manifest"):
        init.initialize_data_root(context)
    assert snapshot(context.data_root) == before


def test_missing_parent_directory_is_not_created(tmp_home):
    context = data_context(tmp_home, "missing-parent/env")
    with pytest.raises(init.InitializationError, match="parent"):
        init.initialize_data_root(context)
    assert not (tmp_home / "missing-parent").exists()


def test_interrupted_creation_leaves_nothing_and_can_be_repeated(tmp_home, monkeypatch):
    context = data_context(tmp_home)
    real = init.create_file_exclusive
    calls = {"n": 0}

    def failing(path, data, mode):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("simulated stop")
        return real(path, data, mode)

    monkeypatch.setattr(init, "create_file_exclusive", failing)
    with pytest.raises(OSError):
        init.initialize_data_root(context)
    assert not context.data_root.exists()
    assert not [p for p in tmp_home.iterdir() if ".init-" in p.name]
    monkeypatch.setattr(init, "create_file_exclusive", real)
    assert init.initialize_data_root(context).action == "created"


def test_leftover_staging_directory_is_reported_but_never_touched(tmp_home):
    context = data_context(tmp_home)
    leftover = tmp_home / f".{context.data_root.name}.init-deadbeef"
    leftover.mkdir()
    (leftover / "kept.txt").write_text("x")
    inspection = init.inspect_environment(context)
    assert inspection.state == init.STATE_ABSENT and inspection.evidence
    init.initialize_data_root(context)
    assert (leftover / "kept.txt").exists()


def test_data_root_owned_by_a_symlinked_file_is_refused(tmp_home):
    context = data_context(tmp_home)
    target = tmp_home / "afile"
    target.write_text("x")
    context.data_root.symlink_to(target)
    context2 = ec.ExecutionContext(**{**context.__dict__, "data_root": context.data_root})
    with pytest.raises(init.InitializationError):
        init.initialize_data_root(context2)


def test_concurrent_first_starts_create_one_environment(tmp_home):
    env = {**os.environ, ec.ENV_HOME: str(tmp_home / "shared-env"), "HOME": str(tmp_home / "home")}
    code = (
        "import sys; from network_lab_mcp import initialization as i, execution_context as e\n"
        "c = e.resolve_context(); r = i.initialize_data_root(c); print(r.action)"
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(8)
    ]
    outputs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), outputs
    actions = sorted(out[0].strip() for out in outputs)
    assert actions.count("created") == 1 and actions.count("already_initialized") == 7
    root = tmp_home / "shared-env"
    assert yaml.safe_load((root / "lab" / "settings.yaml").read_text())["active_topology"] == "sample_lab"


def test_prepare_for_start_never_creates_a_source_checkout_environment(tmp_path, monkeypatch):
    root = make_checkout_tree(tmp_path / "repo")
    context = checkout_context(root)
    monkeypatch.setattr(ec, "current_context", lambda: context)
    init.prepare_for_start()
    assert not (root / "lab" / "settings.yaml").exists()


# ---- source checkout --------------------------------------------------------


def test_new_source_checkout_gets_settings_and_manifest(tmp_path):
    root = make_checkout_tree(tmp_path / "repo")
    context = checkout_context(root)
    result = init.initialize_source_checkout(context, root)
    assert result.action == "created"
    settings = yaml.safe_load((root / "lab" / "settings.yaml").read_text())
    assert settings["active_topology"] == "sample_lab" and "active_access_info" not in settings
    assert (root / "lab" / init.MANIFEST_NAME).is_file()
    before = snapshot(root)
    assert init.initialize_source_checkout(context, root).action == "already_initialized"
    assert snapshot(root) == before
    assert not (root / "logs").exists()  # nothing else is created


def test_existing_settings_in_a_checkout_are_untouched(tmp_path):
    root = make_checkout_tree(tmp_path / "repo")
    (root / "lab" / "settings.yaml").write_text("active_topology: mine\n")
    before = snapshot(root)
    result = init.initialize_source_checkout(checkout_context(root), root)
    assert result.state == init.STATE_EXISTING
    assert snapshot(root) == before


@pytest.mark.parametrize(
    "setup",
    [
        lambda r: (r / "lab" / "topologies" / "private.yaml").write_text("x: 1\n"),
        lambda r: (r / "lab" / "scenarios" / "getting_started.yaml").unlink(),
        lambda r: ((r / "logs" / "terminal").mkdir(parents=True), (r / "logs" / "terminal" / "R1").mkdir()),
        lambda r: (r / "lab" / "init-manifest.json").write_text(
            json.dumps({"schema": 1, "kind": init.MANIFEST_KIND})
        ),
    ],
    ids=["private-definition", "deleted-sample", "runtime-data", "manifest-without-settings"],
)
def test_checkout_with_signs_of_use_is_never_initialized(tmp_path, setup):
    root = make_checkout_tree(tmp_path / "repo")
    setup(root)
    before = snapshot(root)
    with pytest.raises(init.InitializationError):
        init.initialize_source_checkout(checkout_context(root), root)
    assert not (root / "lab" / "settings.yaml").exists()
    after = snapshot(root)
    after.pop("lab/.init.lock", None)
    before.pop("lab/.init.lock", None)
    assert after == before


def test_installer_refuses_a_context_that_is_not_the_target_checkout(tmp_path):
    root = make_checkout_tree(tmp_path / "repo")
    other = make_checkout_tree(tmp_path / "other")
    with pytest.raises(init.InitializationError, match="not the checkout being installed"):
        init.initialize_source_checkout(checkout_context(other), root)
    assert not (other / "lab" / "settings.yaml").exists()


def test_installer_refuses_an_explicit_context(tmp_home):
    context = data_context(tmp_home)
    with pytest.raises(init.InitializationError, match=ec.ENV_HOME):
        init.initialize_source_checkout(context, tmp_home)
    assert not context.data_root.exists()


def test_corrupt_manifest_in_a_checkout_stops(tmp_path):
    root = make_checkout_tree(tmp_path / "repo")
    (root / "lab" / "init-manifest.json").write_text("{bad")
    with pytest.raises(init.InitializationError, match="manifest"):
        init.initialize_source_checkout(checkout_context(root), root)


def test_inspection_is_read_only(tmp_home):
    context = data_context(tmp_home)
    before = snapshot(tmp_home)
    assert init.inspect_environment(context).state == init.STATE_ABSENT
    assert snapshot(tmp_home) == before

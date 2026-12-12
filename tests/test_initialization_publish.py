# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Publishing a new environment never replaces anything that is already there, and
an abrupt stop (SIGKILL of the process) at each boundary leaves a state that is
either complete, empty-and-refused, or absent -- never a half-initialized
environment taken for a finished one. Power loss and OS crashes are not simulated."""

from __future__ import annotations

import errno
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from network_lab_mcp import execution_context as ec
from network_lab_mcp import initialization as init

from test_initialization import checkout_context, data_context, make_checkout_tree, snapshot  # noqa: F401

SRC = str(Path(__file__).resolve().parent.parent / "src")


@pytest.fixture
def tmp_home(tmp_path):
    (tmp_path / "home").mkdir()
    return tmp_path


def staging_leftovers(tmp_home: Path) -> list[str]:
    return [p.name for p in tmp_home.iterdir() if ".init-" in p.name]


# ---- no-overwrite at the moment of publication --------------------------------


def _appear_before_publish(monkeypatch, root: Path, make) -> None:
    """The path appears after the existence check, just before the claim."""
    real = init._publish_directory

    def late(staging, target):
        make(target)
        return real(staging, target)

    monkeypatch.setattr(init, "_publish_directory", late)


@pytest.mark.parametrize(
    "make",
    [
        lambda p: p.mkdir(),
        lambda p: (p.mkdir(), (p / "user.txt").write_text("keep")),
        lambda p: p.write_text("keep"),
        lambda p: p.symlink_to(p.parent / "nowhere"),
    ],
    ids=["empty-directory", "non-empty-directory", "file", "dangling-symlink"],
)
def test_a_path_that_appears_before_publication_is_never_replaced(tmp_home, monkeypatch, make):
    context = data_context(tmp_home)
    _appear_before_publish(monkeypatch, context.data_root, make)
    with pytest.raises(init.InitializationError, match="appeared"):
        init.initialize_data_root(context)
    root = context.data_root
    assert os.path.lexists(root)
    kind = stat.S_IFMT(os.lstat(root).st_mode)
    if kind == stat.S_IFDIR:
        assert sorted(os.listdir(root)) in ([], ["user.txt"])
        assert not (root / "lab").exists() and not (root / init.MANIFEST_NAME).exists()
    elif kind == stat.S_IFREG:
        assert root.read_text() == "keep"
    else:
        assert os.readlink(root).endswith("nowhere")
    assert staging_leftovers(tmp_home) == []  # our own staging directory is removed again


def test_content_put_into_the_claimed_directory_is_not_destroyed(tmp_home, monkeypatch):
    context = data_context(tmp_home)
    real_rename = os.rename

    def rename_after_intruder(src, dst):
        Path(dst, "intruder.txt").write_text("keep")  # an unrelated program wrote into the claimed name
        return real_rename(src, dst)

    monkeypatch.setattr(init.os, "rename", rename_after_intruder)
    with pytest.raises(init.InitializationError, match="Existing content was not changed"):
        init.initialize_data_root(context)
    assert os.listdir(context.data_root) == ["intruder.txt"]
    assert (context.data_root / "intruder.txt").read_text() == "keep"
    assert staging_leftovers(tmp_home) == []


def test_a_different_file_system_is_reported_and_nothing_is_published(tmp_home, monkeypatch):
    context = data_context(tmp_home)

    def cross_device(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(init.os, "rename", cross_device)
    with pytest.raises(init.InitializationError, match="different file system"):
        init.initialize_data_root(context)
    assert not os.path.lexists(context.data_root)  # the claim was given back
    assert staging_leftovers(tmp_home) == []


def test_staging_is_beside_the_data_root_on_the_same_file_system(tmp_home, monkeypatch):
    context = data_context(tmp_home)
    seen = {}
    real = init._publish_directory

    def spy(staging, target):
        seen["same_device"] = os.stat(staging).st_dev == os.stat(target.parent).st_dev
        seen["same_parent"] = staging.parent == target.parent
        return real(staging, target)

    monkeypatch.setattr(init, "_publish_directory", spy)
    init.initialize_data_root(context)
    assert seen == {"same_device": True, "same_parent": True}


@pytest.mark.parametrize("kind", ["dangling", "to-empty-directory"])
def test_a_symlinked_data_root_is_never_followed_or_initialized(tmp_home, kind):
    context = data_context(tmp_home)
    target = tmp_home / "target"
    if kind == "to-empty-directory":
        target.mkdir()
    context.data_root.symlink_to(target)
    with pytest.raises(init.InitializationError):
        init.initialize_data_root(context)
    assert os.path.islink(context.data_root)
    assert not target.exists() or os.listdir(target) == []


# ---- abrupt stops ---------------------------------------------------------------

CRASH = r"""
import os, signal, sys
sys.path.insert(0, %(src)r)
from pathlib import Path
from network_lab_mcp import execution_context as ec, initialization as init
point = sys.argv[1]
def die(*a, **k): os.kill(os.getpid(), signal.SIGKILL)
calls = {"files": 0, "fsync": 0}
if point.startswith("file"):
    real = init.create_file_exclusive
    n = int(point[4:])
    def f(*a, **k):
        calls["files"] += 1
        if calls["files"] == n: die()
        return real(*a, **k)
    init.create_file_exclusive = f
elif point == "before_publish":
    init._publish_directory = die
elif point == "after_claim":
    init.os.rename = die
elif point == "after_publish":
    real = init._fsync_dir
    def g(path):
        if Path(path) == Path(os.environ[ec.ENV_HOME]).parent: die()  # the call that follows the rename
        return real(path)
    init._fsync_dir = g
c = ec.resolve_context()
init.initialize_data_root(c)
"""


def crash_at(tmp_home: Path, point: str) -> None:
    env = {**os.environ, ec.ENV_HOME: str(tmp_home / "env"), "HOME": str(tmp_home / "home")}
    proc = subprocess.run([sys.executable, "-c", CRASH % {"src": SRC}, point], env=env, capture_output=True, text=True)
    assert proc.returncode == -signal.SIGKILL, (point, proc.returncode, proc.stderr)


@pytest.mark.parametrize("point", ["file1", "file3", "file9999"])
def test_a_stop_while_building_leaves_no_data_root_and_a_later_start_succeeds(tmp_home, point):
    if point == "file9999":
        point = "file%d" % (len(init._lab_tree_files()) + 1)  # the manifest, the last file written
    crash_at(tmp_home, point)
    context = data_context(tmp_home, "env")
    assert not os.path.lexists(context.data_root)
    leftovers = staging_leftovers(tmp_home)
    assert len(leftovers) == 1  # reported, never deleted (a killed process cannot clean up, and nobody else may)
    inspection = init.inspect_environment(context)
    assert inspection.state == init.STATE_ABSENT and inspection.evidence
    before = snapshot(tmp_home / leftovers[0])
    assert init.initialize_data_root(context).action == "created"
    assert snapshot(tmp_home / leftovers[0]) == before  # the leftover is untouched
    assert init.inspect_environment(context).state == init.STATE_INITIALIZED


def test_a_stop_just_before_publication_leaves_nothing_usable(tmp_home):
    crash_at(tmp_home, "before_publish")
    context = data_context(tmp_home, "env")
    assert not os.path.lexists(context.data_root)
    assert init.initialize_data_root(context).action == "created"


def test_a_stop_after_claiming_the_name_leaves_an_empty_directory_that_is_refused(tmp_home):
    crash_at(tmp_home, "after_claim")
    context = data_context(tmp_home, "env")
    assert os.listdir(context.data_root) == []
    inspection = init.inspect_environment(context)
    assert inspection.state == init.STATE_EMPTY_EXISTING  # never mistaken for a finished environment
    with pytest.raises(init.InitializationError, match="exists but is empty"):
        init.initialize_data_root(context)
    assert os.listdir(context.data_root) == []  # and never filled in behind the user's back
    assert len(staging_leftovers(tmp_home)) == 1


def test_a_stop_right_after_publication_leaves_a_complete_environment(tmp_home):
    crash_at(tmp_home, "after_publish")
    context = data_context(tmp_home, "env")
    assert init.inspect_environment(context).state == init.STATE_INITIALIZED
    assert init.initialize_data_root(context).action == "already_initialized"
    assert (context.data_root / "lab" / "settings.yaml").is_file()


# ---- coordination between spellings of one path -----------------------------------


def test_two_spellings_of_one_data_root_share_one_initialization_lock(tmp_home):
    (tmp_home / "real-parent").mkdir()
    os.symlink(tmp_home / "real-parent", tmp_home / "alias-parent")
    code = (
        "import sys; from network_lab_mcp import initialization as i, execution_context as e\n"
        "print(i.initialize_data_root(e.resolve_context()).action)"
    )
    procs = []
    for index in range(8):
        parent = "alias-parent" if index % 2 else "real-parent"
        env = {**os.environ, ec.ENV_HOME: str(tmp_home / parent / "env"), "HOME": str(tmp_home / "home")}
        procs.append(subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
    outputs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), outputs
    actions = sorted(out[0].strip() for out in outputs)
    assert actions == ["already_initialized"] * 7 + ["created"]


def test_the_initialization_lock_must_be_a_plain_file_of_this_user(tmp_home):
    context = data_context(tmp_home)
    victim = tmp_home / "victim"
    victim.write_text("keep")
    os.symlink(victim, tmp_home / f".{context.data_root.name}.init.lock")
    with pytest.raises(init.InitializationError):
        init.initialize_data_root(context)
    assert victim.read_text() == "keep"
    assert not os.path.lexists(context.data_root)


# ---- a Source Checkout: file-level creation ----------------------------------------

CHECKOUT_CRASH = r"""
import os, signal, sys
sys.path.insert(0, %(src)r)
from pathlib import Path
from network_lab_mcp import initialization as init
from test_initialization import checkout_context
point = sys.argv[2]
def die(*a, **k): os.kill(os.getpid(), signal.SIGKILL)
if point == "before_link":
    init.os.link = die
elif point == "after_settings":
    real = init.create_file_exclusive
    count = {"n": 0}
    def f(*a, **k):
        count["n"] += 1
        if count["n"] == 2: die()
        return real(*a, **k)
    init.create_file_exclusive = f
init.initialize_source_checkout(checkout_context(Path(sys.argv[1])))
"""


def crash_checkout(root: Path, point: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", CHECKOUT_CRASH % {"src": SRC}, str(root), point],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent)}, capture_output=True, text=True,
    )
    assert proc.returncode == -signal.SIGKILL, (point, proc.returncode, proc.stderr)


def test_checkout_stop_before_settings_is_published_leaves_a_new_checkout(tmp_path):
    root = make_checkout_tree(tmp_path / "checkout")
    (root / "README.md").write_text("unrelated")
    before = snapshot(root)
    crash_checkout(root, "before_link")
    assert not (root / "lab" / "settings.yaml").exists()
    after = snapshot(root)
    added = sorted(set(after) - set(before))
    assert all(name.startswith("lab/.") for name in added)  # only the hidden lock/temporary files of the killed run
    assert {k: v for k, v in after.items() if k in before} == before
    context = checkout_context(root)
    assert init.inspect_environment(context).state == init.STATE_NEW_SOURCE_CHECKOUT  # not mistaken for a used one
    assert init.initialize_source_checkout(context).action == "created"
    assert (root / "README.md").read_text() == "unrelated"


def test_checkout_stop_between_settings_and_manifest_is_a_usable_existing_environment(tmp_path):
    root = make_checkout_tree(tmp_path / "checkout")
    crash_checkout(root, "after_settings")
    settings = root / "lab" / "settings.yaml"
    assert settings.is_file() and settings.stat().st_size > 0  # published whole or not at all
    context = checkout_context(root)
    assert init.inspect_environment(context).state == init.STATE_EXISTING
    assert init.initialize_source_checkout(context).action == "already_initialized"


def test_checkout_initialization_changes_only_settings_and_manifest(tmp_path):
    root = make_checkout_tree(tmp_path / "checkout")
    (root / "README.md").write_text("unrelated")
    (root / "src").mkdir()
    (root / "src" / "module.py").write_text("x = 1\n")
    before = snapshot(root)
    init.initialize_source_checkout(checkout_context(root))
    after = snapshot(root)
    assert {k: v for k, v in after.items() if k in before} == before  # nothing existing changed
    assert sorted(set(after) - set(before)) == ["lab/.init.lock", "lab/init-manifest.json", "lab/settings.yaml"]


def test_a_deleted_sample_in_a_used_checkout_is_not_restored_by_initialization(tmp_path):
    root = make_checkout_tree(tmp_path / "checkout")
    init.initialize_source_checkout(checkout_context(root))
    victim = next(p for p in (root / "lab").rglob("*") if p.is_file() and not p.name.startswith(".") and p.name not in ("settings.yaml", init.MANIFEST_NAME))
    victim.unlink()
    context = checkout_context(root)
    assert init.initialize_source_checkout(context).action == "already_initialized"
    assert not victim.exists()

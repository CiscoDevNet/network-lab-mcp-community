# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Creating a new lab environment, and recognizing an existing one.

One implementation serves the CLI, the MCP server and the installer.

* A package-installed (or explicit) data root is initialized on a normal start
  only when the directory does not exist at all. It is built completely in a
  private staging directory next to it and moved into place with one rename
  onto a name it has just claimed with ``mkdir`` (an existing directory, even
  an empty one, is never replaced), so an interrupted run leaves nothing, an
  empty directory that later starts refuse to use, or a complete environment,
  never a half-initialized data root. Concurrent starts are serialized by a lock
  file beside the data root, and the state is checked again once the lock is
  held.
* A Source Checkout is initialized only when the installer asks for it. Its
  public samples already exist, so a new checkout is recognized by the absence
  of any sign of earlier use; one missing file never makes an environment look
  new.

Nothing here ever overwrites or deletes an existing file, repairs a damaged
``settings.yaml``, restores a deleted sample, changes the permission of an
existing file, or contacts a device. Read-only commands use
:func:`inspect_environment`, which creates nothing.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import shutil
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from network_lab_mcp import execution_context, resources

MANIFEST_NAME = "init-manifest.json"
MANIFEST_SCHEMA = 1
MANIFEST_KIND = "network-lab-environment"
SETTINGS_NAME = "settings.yaml"

LOCK_WAIT_SECONDS = 30.0

# Environment states reported by inspect_environment().
STATE_ABSENT = "absent"
STATE_INITIALIZED = "initialized"
STATE_EXISTING = "existing"
STATE_NEW_SOURCE_CHECKOUT = "new_source_checkout"
STATE_EMPTY_EXISTING = "empty_existing"
STATE_SETTINGS_MISSING_EXISTING = "settings_missing_existing"
STATE_SETTINGS_MISSING_INITIALIZED = "settings_missing_initialized"
STATE_MANIFEST_INVALID = "manifest_invalid"
STATE_NOT_A_DIRECTORY = "not_a_directory"
STATE_FOREIGN_OWNER = "foreign_owner"
STATE_STAGING_LEFTOVER = "staging_leftover"

# States in which a normal start may proceed.
USABLE_STATES = frozenset({STATE_INITIALIZED, STATE_EXISTING})


class InitializationError(Exception):
    """The environment cannot be initialized or used safely. The message is
    safe to show to the user (it never contains credentials)."""


@dataclass(frozen=True)
class Inspection:
    state: str
    detail: str = ""
    evidence: tuple = field(default_factory=tuple)


@dataclass(frozen=True)
class InitializationResult:
    action: str  # "created" | "already_initialized"
    state: str
    created: tuple = field(default_factory=tuple)


# --------------------------------------------------------------------------
# Defaults (single source: the packaged public resources)
# --------------------------------------------------------------------------


def initial_settings_text() -> str:
    """Initial ``settings.yaml``: the packaged example with the access-info
    selection removed (no access-info is selected in a new environment)."""
    example = yaml.safe_load(resources.default_bytes("settings.example.yaml"))
    if not isinstance(example, dict):
        raise InitializationError("The packaged settings template is malformed.")
    example.pop("active_access_info", None)
    body = yaml.safe_dump(example, sort_keys=False, default_flow_style=False, allow_unicode=True)
    return (
        "# Network Lab MCP running-config: which definitions MCP clients use.\n"
        "# Created automatically for a new environment; edit it through the CLI's running-config mode.\n"
        "# No access-info is selected yet, so terminal_open() fails closed until one is.\n" + body
    )


def _manifest_bytes(context: execution_context.ExecutionContext, seeded: list[str]) -> bytes:
    from network_lab_mcp import __version__

    data = {
        "schema": MANIFEST_SCHEMA,
        "kind": MANIFEST_KIND,
        "layout": context.layout,
        "created_by_version": __version__,
        "seeded": sorted(seeded),
    }
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")


# --------------------------------------------------------------------------
# Low-level safe file creation
# --------------------------------------------------------------------------


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def create_file_exclusive(path: Path, data: bytes, mode: int) -> bool:
    """Create `path` with `data` unless something already exists there.

    The content is written to a private temporary file and published with a
    hard link, which fails instead of replacing an existing file, so a
    concurrent creator can never be overwritten. Returns False when the path
    already exists (nothing is changed), True when it was created.
    """
    directory = path.parent
    for _ in range(10):
        tmp = directory / f".{path.name}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
            break
        except FileExistsError:
            continue
    else:
        raise InitializationError(f"Cannot create '{path.name}': no free temporary file name.")
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP):
                raise InitializationError(
                    f"Cannot create '{path.name}': the filesystem does not support hard links, which are used for "
                    "overwrite-safe creation."
                ) from exc
            raise
        _fsync_dir(directory)
        return True
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


class _InitLock:
    """Cross-process lock (flock) held while an environment is created."""

    def __init__(self, path: Path):
        self._path = path
        self._fd: Optional[int] = None

    def __enter__(self) -> "_InitLock":
        try:
            fd = os.open(str(self._path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError as exc:
            raise InitializationError(f"Cannot open the initialization lock '{self._path.name}': {exc.strerror}.") from exc
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            os.close(fd)
            raise InitializationError(f"The initialization lock '{self._path.name}' is not a plain file owned by this user; it was not used.")
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise InitializationError(
                        "Another Network Lab MCP process is initializing this environment; try again shortly."
                    ) from None
                time.sleep(0.05)
        self._fd = fd
        return self

    def __exit__(self, *exc_info) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


# --------------------------------------------------------------------------
# Inspection (read-only)
# --------------------------------------------------------------------------


def _read_manifest(path: Path) -> Optional[dict]:
    """The parsed manifest, None when absent; InitializationError when unusable."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InitializationError(f"The initialization manifest cannot be read: {exc.strerror}.") from exc
    if not stat.S_ISREG(st.st_mode):
        raise InitializationError("The initialization manifest is not a regular file.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InitializationError("The initialization manifest is unreadable or not valid JSON.") from exc
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA or data.get("kind") != MANIFEST_KIND:
        raise InitializationError("The initialization manifest has an unexpected format.")
    return data


def _manifest_path(context: execution_context.ExecutionContext) -> Path:
    if context.layout == execution_context.LAYOUT_SOURCE_CHECKOUT:
        return context.lab_root / MANIFEST_NAME
    return context.data_root / MANIFEST_NAME


def _directory_entries(path: Path) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def _checkout_use_evidence(context: execution_context.ExecutionContext) -> list[str]:
    """Signs that a Source Checkout has been used (or modified) before."""
    lab = context.lab_root
    evidence: list[str] = []
    for name in (SETTINGS_NAME, SETTINGS_NAME + ".tmp", MANIFEST_NAME):
        if os.path.lexists(lab / name):
            evidence.append(f"lab/{name}")
    public = resources.public_default_lab_paths()
    for directory in resources.LAB_DIRECTORIES:
        for entry in _directory_entries(lab / directory):
            if entry.startswith(".") or entry == "__pycache__":
                continue
            if f"{directory}/{entry}" not in public:
                evidence.append(f"lab/{directory}/ has a definition that is not a public sample")
                break
    for item in resources.seeded_defaults():
        if not os.path.lexists(lab / item.lab_path):
            evidence.append(f"public sample lab/{item.lab_path} is missing")
    if any(not e.startswith(".") for e in _directory_entries(context.state_root)):
        evidence.append("logs/ is not empty")
    return evidence


def inspect_environment(context: execution_context.ExecutionContext) -> Inspection:
    """Classify the environment of `context` without creating or changing
    anything."""
    if context.layout == execution_context.LAYOUT_SOURCE_CHECKOUT:
        try:
            manifest = _read_manifest(_manifest_path(context))
        except InitializationError as exc:
            return Inspection(STATE_MANIFEST_INVALID, str(exc))
        settings_exists = os.path.lexists(context.lab_root / SETTINGS_NAME)
        if settings_exists:
            return Inspection(STATE_INITIALIZED if manifest is not None else STATE_EXISTING)
        evidence = tuple(_checkout_use_evidence(context))
        if manifest is not None:
            return Inspection(
                STATE_SETTINGS_MISSING_INITIALIZED,
                "this environment was initialized before but settings.yaml is missing",
                evidence,
            )
        if evidence:
            return Inspection(STATE_SETTINGS_MISSING_EXISTING, "settings.yaml is missing in an environment that has been used", evidence)
        return Inspection(STATE_NEW_SOURCE_CHECKOUT)

    root = context.data_root
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        leftovers = _staging_leftovers(root)
        if leftovers:
            return Inspection(STATE_ABSENT, "an interrupted earlier initialization left a staging directory", tuple(leftovers))
        return Inspection(STATE_ABSENT)
    except OSError as exc:
        return Inspection(STATE_NOT_A_DIRECTORY, f"the data root cannot be examined: {exc.strerror}")
    if not stat.S_ISDIR(st.st_mode):
        return Inspection(STATE_NOT_A_DIRECTORY, "the data root exists but is not a directory")
    if st.st_uid != os.getuid():
        return Inspection(STATE_FOREIGN_OWNER, "the data root is owned by another user")
    try:
        manifest = _read_manifest(root / MANIFEST_NAME)
    except InitializationError as exc:
        return Inspection(STATE_MANIFEST_INVALID, str(exc))
    settings_exists = os.path.lexists(context.lab_root / SETTINGS_NAME)
    entries = [e for e in _directory_entries(root)]
    if manifest is not None:
        if settings_exists:
            return Inspection(STATE_INITIALIZED)
        return Inspection(STATE_SETTINGS_MISSING_INITIALIZED, "this environment was initialized before but lab/settings.yaml is missing")
    if settings_exists:
        return Inspection(STATE_EXISTING)
    if not entries:
        return Inspection(STATE_EMPTY_EXISTING, "the data root exists but is empty")
    return Inspection(STATE_SETTINGS_MISSING_EXISTING, "the data root has content but no lab/settings.yaml", tuple(entries[:5]))


def _staging_leftovers(data_root: Path) -> list[str]:
    parent = data_root.parent
    prefix = f".{data_root.name}.init-"
    return sorted(e for e in _directory_entries(parent) if e.startswith(prefix))


def explain_unusable(context: execution_context.ExecutionContext, inspection: Inspection) -> str:
    """User-facing text for a state in which a normal start must stop."""
    where = context.data_root
    state = inspection.state
    if state == STATE_EMPTY_EXISTING:
        return (
            f"The data directory '{where}' exists but is empty. An existing directory is never initialized "
            "automatically. Remove the empty directory to let Network Lab MCP create a new environment, or point "
            f"{execution_context.ENV_HOME} at a different path."
        )
    if state in (STATE_SETTINGS_MISSING_EXISTING, STATE_SETTINGS_MISSING_INITIALIZED):
        if context.layout == execution_context.LAYOUT_SOURCE_CHECKOUT:
            return (
                f"lab/settings.yaml is missing from the Source Checkout '{where}'. If this is a new checkout, run "
                "./install.sh; if it was used before, restore settings.yaml from a backup. It is not recreated "
                "automatically, because an existing environment must never be mistaken for a new one."
            )
        return (
            f"lab/settings.yaml is missing from the data directory '{where}', which already has content. It is not "
            "recreated automatically. Restore it from a backup, or use a different data directory."
        )
    if state == STATE_MANIFEST_INVALID:
        return f"The initialization manifest in '{where}' is unusable ({inspection.detail}). Nothing was changed."
    if state == STATE_NOT_A_DIRECTORY:
        return f"The data root '{where}' is not usable: {inspection.detail}."
    if state == STATE_FOREIGN_OWNER:
        return f"The data root '{where}' is owned by another user; it will not be used."
    return f"The environment at '{where}' is not in a usable state ({state})."


# --------------------------------------------------------------------------
# Initialization
# --------------------------------------------------------------------------


def _lab_tree_files() -> list[tuple[str, bytes, int]]:
    """(lab-relative path, content, mode) of every file a new environment gets."""
    files = [(SETTINGS_NAME, initial_settings_text().encode("utf-8"), 0o600)]
    for item in resources.seeded_defaults():
        files.append((item.lab_path, resources.default_bytes(item.package_file), 0o600))
    return files


def _publish_directory(staging: Path, root: Path) -> None:
    """Move the completed `staging` directory to `root` without ever replacing
    something that is already there.

    ``rename`` alone is not enough: onto an existing *empty* directory it
    succeeds and silently replaces it, and Python has no portable no-replace
    flag. So the name is claimed first with ``mkdir``, which fails when anything
    exists at `root` (a file, a link, an empty or a non-empty directory). The
    rename then lands on the empty directory this call just created; if anyone
    put something into it in the meantime the rename fails (ENOTEMPTY) and that
    content is left untouched. Staging sits beside `root`, on the same file
    system; a different file system fails with EXDEV and nothing is published.

    A stop between the ``mkdir`` and the ``rename`` leaves an empty data root,
    which a later start recognizes as an existing empty directory and refuses
    to initialize (it never mistakes it for a finished environment). This
    coordinates Network Lab MCP processes (which also hold the initialization
    lock); a program that ignores the lock and recreates the path in the instant
    between the claim and the rename is outside what can be prevented.
    """
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        raise InitializationError(f"'{root}' appeared while it was being created; nothing was changed.") from None
    except OSError as exc:
        raise InitializationError(f"Cannot create the data directory '{root}': {exc.strerror}.") from exc
    try:
        os.rename(staging, root)
    except OSError as exc:
        try:
            os.rmdir(root)  # only the empty directory claimed above; fails if anything was put into it
        except OSError:
            pass
        if exc.errno == errno.EXDEV:
            raise InitializationError(f"'{root}' is on a different file system than its staging directory; nothing was published.") from exc
        raise InitializationError(f"Cannot publish the data directory '{root}': {exc.strerror}. Existing content was not changed.") from exc
    _fsync_dir(root.parent)


def initialize_data_root(context: execution_context.ExecutionContext) -> InitializationResult:
    """Create the data root of a package-installed or explicit context.

    Only a data root that does not exist is created. Returns
    ``already_initialized`` when another process completed it first or the
    environment already exists; raises InitializationError for any state that
    must not be touched.
    """
    if context.layout != execution_context.LAYOUT_DATA_ROOT:
        raise InitializationError("This environment is a Source Checkout; it is initialized by ./install.sh only.")
    root = context.data_root
    parent = root.parent
    if not parent.is_dir():
        raise InitializationError(
            f"The parent directory '{parent}' of the data root does not exist; it is not created automatically."
        )
    # Checked once without the lock so that starting an existing environment
    # never creates anything (not even the lock file), and again under it.
    early = inspect_environment(context)
    if early.state in USABLE_STATES:
        return InitializationResult("already_initialized", early.state)
    with _InitLock(parent / f".{root.name}.init.lock"):
        inspection = inspect_environment(context)
        if inspection.state in USABLE_STATES:
            return InitializationResult("already_initialized", inspection.state)
        if inspection.state != STATE_ABSENT:
            raise InitializationError(explain_unusable(context, inspection))

        staging = parent / f".{root.name}.init-{secrets.token_hex(6)}"
        try:
            os.mkdir(staging, 0o700)
        except OSError as exc:
            raise InitializationError(f"Cannot create the data directory under '{parent}': {exc.strerror}.") from exc
        try:
            os.chmod(staging, 0o700)
            created: list[str] = []
            lab = staging / "lab"
            os.mkdir(lab, 0o700)
            os.mkdir(staging / "state", 0o700)
            for directory in resources.LAB_DIRECTORIES:
                os.mkdir(lab / directory, 0o700)
            for rel, data, mode in _lab_tree_files():
                target = lab / rel
                if not create_file_exclusive(target, data, mode):
                    raise InitializationError(f"Unexpected existing file while creating '{rel}'.")
                created.append(rel)
            if not create_file_exclusive(staging / MANIFEST_NAME, _manifest_bytes(context, created), 0o600):
                raise InitializationError("Unexpected existing manifest while creating the environment.")
            for path in (lab, staging):
                _fsync_dir(path)
            _publish_directory(staging, root)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)  # our own staging directory only
            raise
        return InitializationResult("created", STATE_INITIALIZED, tuple(created))


def initialize_source_checkout(
    context: execution_context.ExecutionContext, expected_root: Optional[Path] = None
) -> InitializationResult:
    """Create ``lab/settings.yaml`` for a new Source Checkout (installer use).

    Refuses (InitializationError) when the checkout shows any sign of earlier
    use but has no settings.yaml, or when the resolved context is not the
    checkout the installer is working on.
    """
    if context.layout != execution_context.LAYOUT_SOURCE_CHECKOUT:
        raise InitializationError(
            "The resolved environment is not a Source Checkout "
            f"({context.resolution_source}: '{context.data_root}'). "
            f"If {execution_context.ENV_HOME} is set it overrides the checkout; unset it and run the installer again."
        )
    if expected_root is not None:
        try:
            same = os.path.samefile(expected_root, context.data_root)
        except OSError:
            same = False
        if not same:
            raise InitializationError(
                f"The resolved Source Checkout '{context.data_root}' is not the checkout being installed "
                f"('{expected_root}'). Nothing was initialized."
            )
    lab = context.lab_root
    if not lab.is_dir():
        raise InitializationError(f"'{lab}' does not exist; the checkout is incomplete.")
    early = inspect_environment(context)
    if early.state in USABLE_STATES:
        return InitializationResult("already_initialized", early.state)
    with _InitLock(lab / ".init.lock"):
        inspection = inspect_environment(context)
        if inspection.state in USABLE_STATES:
            return InitializationResult("already_initialized", inspection.state)
        if inspection.state != STATE_NEW_SOURCE_CHECKOUT:
            raise InitializationError(explain_unusable(context, inspection))
        created: list[str] = []
        # settings.yaml first, the manifest last: a stop in between leaves an
        # environment that already counts as existing.
        if not create_file_exclusive(lab / SETTINGS_NAME, initial_settings_text().encode("utf-8"), 0o666 & ~_current_umask()):
            return InitializationResult("already_initialized", STATE_EXISTING)
        created.append(SETTINGS_NAME)
        create_file_exclusive(
            _manifest_path(context), _manifest_bytes(context, created), 0o666 & ~_current_umask()
        )
        return InitializationResult("created", STATE_INITIALIZED, tuple(created))


def _current_umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


def prepare_for_start() -> execution_context.ExecutionContext:
    """What a normal start of the CLI or MCP server does about the environment.

    A package-installed or explicit data root that does not exist yet is
    created; a Source Checkout is left alone (the installer initializes it).
    Raises ContextResolutionError or InitializationError; callers report the
    message and stop, they never fall back to another environment.
    """
    context = execution_context.current_context()
    if context.layout == execution_context.LAYOUT_DATA_ROOT:
        initialize_data_root(context)
    return context


def verify_source_checkout(expected_root: Path) -> list[str]:
    """Problems that stop `expected_root` from being recognized as the active
    Source Checkout of this interpreter (empty when it is). Installer use."""
    problems: list[str] = []
    try:
        installation = execution_context.detect_installation()
    except execution_context.ContextResolutionError as exc:
        return [str(exc)]
    if installation.metadata_state != execution_context.METADATA_EDITABLE_VERIFIED:
        problems.append(f"the package is not a verified editable installation ({installation.metadata_state})")
    try:
        context = execution_context.resolve_context()
    except execution_context.ContextResolutionError as exc:
        return problems + [str(exc)]
    if context.layout != execution_context.LAYOUT_SOURCE_CHECKOUT:
        problems.append(
            f"the resolved environment is '{context.data_root}' ({context.resolution_source}), not the Source Checkout; "
            f"{execution_context.ENV_HOME} overrides a checkout when it is set"
        )
    else:
        try:
            if not os.path.samefile(context.data_root, expected_root):
                problems.append(f"the resolved Source Checkout is '{context.data_root}', not '{expected_root}'")
            if not os.path.samefile(context.lab_root, expected_root / "lab"):
                problems.append("the resolved lab root is not the lab/ directory of the checkout")
        except OSError:
            problems.append("the checkout directories cannot be compared")
    return problems


def main(argv: Optional[list[str]] = None) -> int:
    """Installer entry: ``python -m network_lab_mcp.initialization
    (verify | source-checkout) --expect-root DIR``. Not a user-facing command."""
    args = list(sys.argv[1:] if argv is None else argv)
    usage = "usage: python -m network_lab_mcp.initialization (verify | source-checkout) --expect-root DIR"
    if len(args) != 3 or args[0] not in ("verify", "source-checkout") or args[1] != "--expect-root":
        print(usage, file=sys.stderr)
        return 64
    expected = Path(args[2])
    if args[0] == "verify":
        problems = verify_source_checkout(expected)
        if problems:
            for problem in problems:
                print(f"% {problem}", file=sys.stderr)
            return 2
        context = execution_context.resolve_context()
        print(f"verified: source checkout '{context.data_root}', lab '{context.lab_root}'")
        return 0
    try:
        context = execution_context.resolve_context()
        result = initialize_source_checkout(context, expected)
    except (execution_context.ContextResolutionError, InitializationError) as exc:
        print(f"% {exc}", file=sys.stderr)
        return 2
    print(f"initialization: {result.action} ({result.state})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

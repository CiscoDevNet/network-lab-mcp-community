# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""``network-lab doctor``: a read-only check of this installation.

The doctor reports; it never repairs. It creates no data root, settings file,
manifest, lock, tmux socket or session, changes no permission, contacts no
device and starts no other Network Lab MCP process. Checks that were not
performed are reported as NOT_TESTED, never as PASS.

Exit status: 1 when any check FAILs, otherwise 0 (WARN, NOT_TESTED and
NOT_APPLICABLE do not fail the run).
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from network_lab_mcp import execution_context, initialization, lab, resources

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"
NOT_TESTED = "NOT_TESTED"
NOT_APPLICABLE = "NOT_APPLICABLE"

MIN_PYTHON = (3, 10)
ENTRY_POINTS = ("network-lab", "network-lab-mcp")


@dataclass(frozen=True)
class Check:
    status: str
    name: str
    detail: str = ""


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


def _own_entry_points() -> dict[str, str]:
    """Absolute paths of this installation's entry points that exist."""
    found: dict[str, str] = {}
    bin_dir = Path(sys.executable).parent
    for name in ENTRY_POINTS:
        candidate = bin_dir / name
        if candidate.is_file():
            found[name] = str(candidate)
    return found


def _tmux_socket_path(socket_name: str) -> str:
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"
    return os.path.join(base, f"tmux-{os.getuid()}", socket_name)


def _check_python() -> list[Check]:
    version = ".".join(str(p) for p in sys.version_info[:3])
    status = PASS if sys.version_info[:2] >= MIN_PYTHON else FAIL
    return [Check(status, "Python", f"{version} at {sys.executable} (requires >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]})")]


def _check_package() -> list[Check]:
    import network_lab_mcp

    out = []
    version = network_lab_mcp.__version__
    out.append(Check(PASS if version != "unavailable" else WARN, "Package version", version))
    out.append(Check(PASS, "Package location", str(execution_context.package_directory())))
    return out


def _check_installation() -> tuple[list[Check], Optional[execution_context.Installation]]:
    try:
        installation = execution_context.detect_installation()
    except execution_context.ContextResolutionError as exc:
        return [Check(FAIL, "Installation", str(exc))], None
    editable = {
        execution_context.METADATA_EDITABLE_VERIFIED: "editable installation, verified against the running code",
        execution_context.METADATA_NOT_EDITABLE: "regular (non-editable) installation",
        execution_context.METADATA_MISSING_CHECKOUT_LAYOUT: "no installation record; running from a source tree",
        execution_context.METADATA_MISSING: "no installation record",
    }[installation.metadata_state]
    return [Check(PASS, "Installation mode", f"{installation.mode} ({editable})")], installation


def _check_context() -> tuple[list[Check], Optional[execution_context.ExecutionContext]]:
    try:
        context = execution_context.resolve_context()
    except execution_context.ContextResolutionError as exc:
        return [Check(FAIL, "Execution context", str(exc))], None
    out = [
        Check(PASS, "Execution context", f"resolved from {context.resolution_source}"),
        Check(PASS, "Data root", str(context.data_root)),
        Check(PASS, "Lab root", str(context.lab_root)),
        Check(PASS, "State root", str(context.state_root)),
        Check(PASS, "Runtime namespace", f"tmux socket '{context.tmux_socket}' (context {context.context_id})"),
    ]
    if execution_context.ENV_HOME in os.environ:
        out.append(Check(PASS, execution_context.ENV_HOME, "set; it overrides any Source Checkout"))
    return out, context


def _check_environment(context: execution_context.ExecutionContext) -> list[Check]:
    inspection = initialization.inspect_environment(context)
    state = inspection.state
    if state in initialization.USABLE_STATES:
        return [Check(PASS, "Initialization state", state)]
    if state == initialization.STATE_ABSENT:
        return [
            Check(
                WARN,
                "Initialization state",
                "the data directory does not exist yet; it is created automatically the first time network-lab or "
                "network-lab-mcp starts",
            )
        ]
    if state == initialization.STATE_NEW_SOURCE_CHECKOUT:
        return [Check(WARN, "Initialization state", "new Source Checkout without settings.yaml; run ./install.sh")]
    return [Check(FAIL, "Initialization state", initialization.explain_unusable(context, inspection))]


def _check_settings(context: execution_context.ExecutionContext) -> list[Check]:
    settings_path = context.lab_root / initialization.SETTINGS_NAME
    if not os.path.lexists(settings_path):
        return [Check(NOT_APPLICABLE, "settings.yaml", "not present")]
    try:
        settings = lab.read_settings(context.lab_root)
        topology = lab.get_active_topology_name(settings)
        scenario = lab.get_active_scenario_name(settings)
        references = lab.get_active_reference_names(settings)
        access = lab.get_active_access_info_name(settings)
    except lab.LabConfigError as exc:
        return [Check(FAIL, "settings.yaml", str(exc))]
    out = [Check(PASS, "settings.yaml", "readable")]
    for label, kind, names in (
        ("Active topology", "topology", [topology]),
        ("Active scenario", "scenario", [scenario]),
        ("Active references", "reference", references),
    ):
        missing = [n for n in names if lab.definition_file_state(kind, n, context.lab_root) != "exact"]
        out.append(Check(FAIL if missing else PASS, label, ", ".join(names) + (f" (missing: {', '.join(missing)})" if missing else "")))
    if access:
        exists = lab.definition_file_state("access_info", access, context.lab_root) == "exact"
        out.append(Check(PASS if exists else FAIL, "Active access-info", "selected" if exists else "selected but missing"))
    else:
        out.append(Check(PASS, "Active access-info", "not selected (terminal_open fails closed until one is)"))
    return out


def _is_unmodified_public_sample(entry: "os.DirEntry[str]") -> bool:
    """The seeded sample access-info carries only documentation addresses; once edited it is private."""
    try:
        sample = resources.default_bytes("access_info_sample_lab.yaml")
        with open(entry.path, "rb") as handle:
            return handle.read() == sample
    except (OSError, KeyError, ValueError):
        return False


def _check_permissions(context: execution_context.ExecutionContext) -> list[Check]:
    directory = context.lab_root / "access-info"
    loose = 0
    total = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return [Check(NOT_APPLICABLE, "Private file permissions", "no access-info directory")]
    for entry in entries:
        if not entry.name.endswith(".yaml") or entry.is_symlink():
            continue
        total += 1
        if stat.S_IMODE(entry.stat().st_mode) & 0o077 and not _is_unmodified_public_sample(entry):
            loose += 1
    if loose:
        return [
            Check(
                WARN,
                "Private file permissions",
                f"{loose} of {total} access-info file(s) are readable by other users; nothing was changed. "
                "Run: chmod 600 <lab root>/access-info/*.yaml (an explicit CLI commit of an access-info "
                "definition also tightens its permission).",
            )
        ]
    return [Check(PASS, "Private file permissions", f"{total} access-info file(s), owner-only or the unmodified public sample")]


def _check_system_commands() -> list[Check]:
    out = []
    for command, needed in (
        ("tmux", "terminal sessions"),
        ("ssh", "SSH devices and host-key trust"),
    ):
        path = shutil.which(command)
        out.append(Check(PASS if path else WARN, command, path or f"not found (needed for {needed})"))
    telnet = shutil.which("telnet")
    out.append(Check(PASS if telnet else NOT_APPLICABLE, "telnet", telnet or "not found (only needed for Telnet devices)"))
    return out


def _check_entry_points() -> list[Check]:
    out = []
    own = _own_entry_points()
    path_dirs = []
    for name in ENTRY_POINTS:
        selected = shutil.which(name)
        mine = own.get(name)
        if selected is None:
            out.append(
                Check(
                    WARN,
                    f"PATH: {name}",
                    "not found on PATH. Add the installation's bin directory to PATH"
                    + (f" or run {mine} directly" if mine else ""),
                )
            )
            continue
        path_dirs.append(os.path.dirname(selected))
        if mine and not _same_file(selected, mine):
            out.append(
                Check(
                    WARN,
                    f"PATH: {name}",
                    f"PATH selects {selected}, which is a different installation from this one. "
                    f"Run this installation explicitly as {mine}",
                )
            )
        else:
            out.append(Check(PASS, f"PATH: {name}", selected))
    if len(set(path_dirs)) > 1:
        out.append(Check(WARN, "Entry point consistency", "network-lab and network-lab-mcp are selected from different directories"))
    if own:
        out.append(Check(PASS, "This installation's entry points", "; ".join(f"{k}={v}" for k, v in sorted(own.items()))))
    return out


def _check_runtime(context: Optional[execution_context.ExecutionContext]) -> list[Check]:
    if context is None:
        return [Check(NOT_TESTED, "tmux socket", "no execution context")]
    path = _tmux_socket_path(context.tmux_socket)
    present = os.path.exists(path)
    return [
        Check(
            PASS,
            "tmux socket",
            f"{'present' if present else 'not created yet'} at {path}; sessions were not inspected",
        )
    ]


def _check_session_lock_directory() -> list[Check]:
    """Static, read-only view of the directory that holds the cross-process
    session locks. It uses the same resolver and safety judgement as lock
    acquisition, creates nothing, and cannot promise that a later acquisition
    succeeds (another process may hold a lock, or the directory may change)."""
    from network_lab_mcp import session_locks

    location = session_locks.inspect_lock_location()
    where = f"{location.path} (tmux socket base {location.base})"
    if location.state == "ok":
        return [Check(PASS, "Session lock directory", f"{where}: exists, owner this user, mode {location.mode:04o}; safe to use (static check)")]
    if location.state == "absent":
        return [Check(PASS, "Session lock directory", f"{where}: not created yet, which is normal; it is created with mode 0700 on first terminal use (static check)")]
    if location.state == "unsafe":
        return [Check(FAIL, "Session lock directory", f"{where}: {location.detail}; terminal operations will refuse to run until this is fixed. Nothing was changed")]
    return [Check(NOT_TESTED, "Session lock directory", f"{where}: could not be diagnosed ({location.detail})")]


def run_checks() -> list[Check]:
    checks: list[Check] = []
    checks += _check_python()
    checks += _check_package()
    install_checks, _ = _check_installation()
    checks += install_checks
    context_checks, context = _check_context()
    checks += context_checks
    if context is not None:
        checks += _check_environment(context)
        checks += _check_settings(context)
        checks += _check_permissions(context)
    checks += _check_system_commands()
    checks += _check_entry_points()
    checks += _check_runtime(context)
    checks += _check_session_lock_directory()
    checks.append(
        Check(
            NOT_TESTED,
            "MCP protocol",
            "not tested: the doctor does not start the MCP server (no initialize / tools/list was performed)",
        )
    )
    checks.append(
        Check(
            WARN,
            "Limitation",
            "separate environments isolate their terminal sessions, but nothing prevents two environments from "
            "operating the same physical device at the same time",
        )
    )
    return checks


def run_doctor() -> int:
    checks = run_checks()
    width = max(len(c.name) for c in checks)
    print("Network Lab MCP doctor (read-only)")
    print()
    for check in checks:
        print(f"[{check.status:<14}] {check.name:<{width}}  {check.detail}")
    counts = {s: sum(1 for c in checks if c.status == s) for s in (PASS, WARN, FAIL, NOT_TESTED, NOT_APPLICABLE)}
    print()
    print("Summary: " + ", ".join(f"{n} {s}" for s, n in counts.items()))
    return 1 if counts[FAIL] else 0

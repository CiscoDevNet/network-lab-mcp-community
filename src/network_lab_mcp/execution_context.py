# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Execution Context: which lab environment this process operates on.

The context is decided once, when the process starts, and never changes
while it runs. It names the data root (definitions, settings, access-info),
the state root (terminal logs, recording state, host-key event log) and the
tmux socket that isolates this environment's terminal sessions. Every
component (CLI, MCP server, installer, doctor) asks this module instead of
computing paths on its own.

Resolution order:

1. ``NETWORK_LAB_HOME`` (explicit): an absolute directory that holds ``lab/``
   and ``state/``.
2. Source Checkout: the running package is the editable installation of a
   repository checkout; the checkout's own ``lab/`` and ``logs/`` are used
   exactly as they always were, with the original tmux socket.
3. The default data root ``~/.network-lab`` for a package installed
   normally (for example by pipx).

Resolving a context never creates, writes or contacts anything; creating a
new data root is the job of :mod:`network_lab_mcp.initialization`. An
unusable explicit value or inconsistent installation metadata is an error:
no other environment is ever substituted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
from dataclasses import dataclass
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import unquote, urlparse

DISTRIBUTION_NAME = "network-lab-mcp"
ENV_HOME = "NETWORK_LAB_HOME"
DEFAULT_DATA_DIRNAME = ".network-lab"

# The tmux socket every checkout has always used. Kept for Source Checkout
# contexts so that sessions that already exist stay reachable.
SOURCE_CHECKOUT_SOCKET = "network-lab-mcp"

MODE_SOURCE_CHECKOUT = "source_checkout"
MODE_PACKAGE_INSTALLED = "package_installed"

SOURCE_EXPLICIT = "explicit_env"
SOURCE_SOURCE_CHECKOUT = "source_checkout"
SOURCE_DEFAULT_DATA_ROOT = "default_data_root"

LAYOUT_SOURCE_CHECKOUT = "source_checkout"
LAYOUT_DATA_ROOT = "data_root"

# How the installation metadata of the running package was classified.
METADATA_EDITABLE_VERIFIED = "editable_verified"
METADATA_NOT_EDITABLE = "not_editable"
METADATA_MISSING_CHECKOUT_LAYOUT = "missing_checkout_layout"
METADATA_MISSING = "missing"

_PROJECT_NAME_RE = re.compile(r'^name\s*=\s*"' + re.escape(DISTRIBUTION_NAME) + r'"\s*$', re.MULTILINE)


class ContextResolutionError(Exception):
    """The execution context cannot be determined safely."""


@dataclass(frozen=True)
class Installation:
    """How the running Network Lab MCP package is installed."""

    mode: str
    metadata_state: str
    package_dir: Path
    source_root: Optional[Path]


@dataclass(frozen=True)
class ExecutionContext:
    context_id: str
    installation_mode: str
    resolution_source: str
    layout: str
    program_root: Optional[Path]
    data_root: Path
    lab_root: Path
    state_root: Path
    tmux_socket: str

    @property
    def terminal_logs_root(self) -> Path:
        return self.state_root / "terminal"

    @property
    def recording_state_root(self) -> Path:
        return self.state_root / "recording"

    @property
    def host_key_event_log(self) -> Path:
        return self.state_root / "hostkey-tofu.log"

    def describe(self) -> dict[str, str]:
        """Display-safe description (no credentials are ever part of it)."""
        return {
            "installation_mode": self.installation_mode,
            "resolution_source": self.resolution_source,
            "layout": self.layout,
            "context_id": self.context_id,
            "data_root": str(self.data_root),
            "lab_root": str(self.lab_root),
            "state_root": str(self.state_root),
            "tmux_socket": self.tmux_socket,
        }


# --------------------------------------------------------------------------
# Installation detection
# --------------------------------------------------------------------------


def package_directory() -> Path:
    """Directory of the running ``network_lab_mcp`` package."""
    return Path(__file__).resolve().parent


def _checkout_root_for(package_dir: Path) -> Optional[Path]:
    """Repository root when `package_dir` sits in a Network Lab MCP source
    tree (``<root>/src/network_lab_mcp`` next to its ``pyproject.toml``)."""
    if package_dir.parent.name != "src":
        return None
    root = package_dir.parent.parent
    pyproject = root / "pyproject.toml"
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return None
    if not _PROJECT_NAME_RE.search(text):
        return None
    return root


def _file_url_to_path(url: str) -> Optional[Path]:
    parsed = urlparse(url)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    path = unquote(parsed.path)
    if not path or not os.path.isabs(path):
        return None
    return Path(path)


def _metadata_lives_inside(distribution: Any, root: Path) -> bool:
    location = getattr(distribution, "_path", None)
    if location is None:
        return False
    try:
        Path(str(location)).resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def detect_installation(
    package_dir: Optional[Path] = None,
    distribution: Any = None,
) -> Installation:
    """Classify the running installation from its PEP 610 metadata.

    `distribution` is an ``importlib.metadata.Distribution`` (or None when the
    package is not installed). The metadata identifies an installation; it is
    not a security boundary, so an editable claim is cross-checked against the
    code that is actually running.
    """
    package_dir = (package_dir or package_directory()).resolve()
    if distribution is None:
        try:
            distribution = importlib_metadata.distribution(DISTRIBUTION_NAME)
        except importlib_metadata.PackageNotFoundError:
            distribution = None

    if distribution is None:
        root = _checkout_root_for(package_dir)
        if root is not None:
            # Started straight from a source tree without an installation
            # record (for example through PYTHONPATH): still that checkout.
            return Installation(MODE_SOURCE_CHECKOUT, METADATA_MISSING_CHECKOUT_LAYOUT, package_dir, root)
        return Installation(MODE_PACKAGE_INSTALLED, METADATA_MISSING, package_dir, None)

    raw = None
    try:
        raw = distribution.read_text("direct_url.json")
    except OSError:
        raw = None
    if raw is None:
        root = _checkout_root_for(package_dir)
        if root is not None and _metadata_lives_inside(distribution, root):
            # The only record found is the build metadata (*.egg-info) that
            # sits inside the source tree being run, which carries no
            # installation record. Same as running the tree directly.
            return Installation(MODE_SOURCE_CHECKOUT, METADATA_MISSING_CHECKOUT_LAYOUT, package_dir, root)
        return Installation(MODE_PACKAGE_INSTALLED, METADATA_NOT_EDITABLE, package_dir, None)

    try:
        info = json.loads(raw)
    except ValueError as exc:
        raise ContextResolutionError(
            "The installation record (direct_url.json) of this Network Lab MCP package is not valid JSON, so the "
            "installation type cannot be determined safely. Reinstall the package."
        ) from exc
    if not isinstance(info, dict):
        raise ContextResolutionError(
            "The installation record (direct_url.json) of this Network Lab MCP package is malformed. Reinstall the package."
        )
    dir_info = info.get("dir_info")
    editable = isinstance(dir_info, dict) and dir_info.get("editable") is True
    if not editable:
        return Installation(MODE_PACKAGE_INSTALLED, METADATA_NOT_EDITABLE, package_dir, None)

    url = info.get("url")
    source_dir = _file_url_to_path(url) if isinstance(url, str) else None
    if source_dir is None:
        raise ContextResolutionError(
            "This package is an editable installation but its recorded source location is not a local directory. "
            "Reinstall it with 'pip install -e <checkout>'."
        )
    root = source_dir.resolve()
    try:
        is_project = bool(_PROJECT_NAME_RE.search((root / "pyproject.toml").read_text(encoding="utf-8")))
    except OSError:
        is_project = False
    if not is_project:
        raise ContextResolutionError(
            f"This package is an editable installation of '{source_dir}', which is not a Network Lab MCP checkout "
            "(pyproject.toml missing or for another project). Reinstall it from the intended checkout."
        )
    expected_package = root / "src" / "network_lab_mcp"
    try:
        same = os.path.samefile(expected_package, package_dir)
    except OSError:
        same = False
    if not same:
        raise ContextResolutionError(
            f"The editable installation record points to '{root}', but the running package is '{package_dir}'. "
            "Run the entry point of the checkout you intend to use, or reinstall."
        )
    return Installation(MODE_SOURCE_CHECKOUT, METADATA_EDITABLE_VERIFIED, package_dir, root)


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


def _canonical(path: str) -> Path:
    return Path(os.path.realpath(path))


def compute_context_id(data_root: Path) -> str:
    """Stable identifier of a data root. The same directory reached through a
    symlink, a relative detour or (on macOS) another spelling of its case maps
    to the same identifier."""
    text = os.path.realpath(str(data_root))
    if sys.platform == "darwin":
        text = text.casefold()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _default_data_root(environ: Mapping[str, str]) -> Path:
    home = environ.get("HOME")
    if not home or not os.path.isabs(home):
        try:
            import pwd

            home = pwd.getpwuid(os.getuid()).pw_dir
        except (ImportError, KeyError, OSError):
            home = None
    if not home or not os.path.isabs(home):
        raise ContextResolutionError("The home directory cannot be determined, so the default data root is unknown.")
    return Path(home) / DEFAULT_DATA_DIRNAME


def _explicit_data_root(value: str) -> Path:
    if not value.strip():
        raise ContextResolutionError(f"{ENV_HOME} is set but empty. Unset it or give an absolute directory path.")
    if "\0" in value:
        raise ContextResolutionError(f"{ENV_HOME} contains an invalid character.")
    if not os.path.isabs(value):
        raise ContextResolutionError(
            f"{ENV_HOME} must be an absolute path (got a relative path), so that it cannot depend on the working directory."
        )
    return Path(value)


def _validate_data_root(path: Path, label: str) -> Path:
    """Canonicalize a data root and reject unusable or conflicting layouts."""
    try:
        real = _canonical(str(path))
    except (OSError, RuntimeError) as exc:
        raise ContextResolutionError(f"The {label} '{path}' cannot be resolved: {exc}.") from exc
    if real.exists() and not real.is_dir():
        raise ContextResolutionError(f"The {label} '{real}' exists but is not a directory.")
    if real.is_dir():
        if (real / "pyproject.toml").is_file() and _checkout_root_for(real / "src" / "network_lab_mcp") == real:
            raise ContextResolutionError(
                f"The {label} '{real}' is a Network Lab MCP source checkout. A checkout is used directly "
                f"(run its own entry point); {ENV_HOME} must name a separate data directory."
            )
        if (real / "logs").exists() and not (real / "state").exists() and (real / "lab").exists():
            raise ContextResolutionError(
                f"The {label} '{real}' has the source-checkout layout (lab/ and logs/) rather than lab/ and state/. "
                "Use a different directory or use that checkout directly."
            )
    return real


def _build_data_root_context(data_root: Path, installation: Installation, source: str) -> ExecutionContext:
    cid = compute_context_id(data_root)
    return ExecutionContext(
        context_id=cid,
        installation_mode=installation.mode,
        resolution_source=source,
        layout=LAYOUT_DATA_ROOT,
        program_root=installation.source_root,
        data_root=data_root,
        lab_root=data_root / "lab",
        state_root=data_root / "state",
        tmux_socket=f"{SOURCE_CHECKOUT_SOCKET}-{cid}",
    )


def resolve_context(
    environ: Optional[Mapping[str, str]] = None,
    package_dir: Optional[Path] = None,
    distribution: Any = None,
) -> ExecutionContext:
    """Determine the execution context. Read-only: nothing is created."""
    env = os.environ if environ is None else environ
    installation = detect_installation(package_dir, distribution)

    explicit = env.get(ENV_HOME)
    if explicit is not None:
        data_root = _validate_data_root(_explicit_data_root(explicit), f"{ENV_HOME} directory")
        if installation.source_root is not None and os.path.realpath(str(installation.source_root)) == str(data_root):
            raise ContextResolutionError(
                f"{ENV_HOME} names the source checkout itself ('{data_root}'). Unset {ENV_HOME} to use the checkout, "
                "or name a separate data directory."
            )
        return _build_data_root_context(data_root, installation, SOURCE_EXPLICIT)

    if installation.mode == MODE_SOURCE_CHECKOUT and installation.source_root is not None:
        root = _canonical(str(installation.source_root))
        return ExecutionContext(
            context_id=compute_context_id(root),
            installation_mode=MODE_SOURCE_CHECKOUT,
            resolution_source=SOURCE_SOURCE_CHECKOUT,
            layout=LAYOUT_SOURCE_CHECKOUT,
            program_root=root,
            data_root=root,
            lab_root=root / "lab",
            state_root=root / "logs",
            tmux_socket=SOURCE_CHECKOUT_SOCKET,
        )

    data_root = _validate_data_root(_default_data_root(env), "default data root")
    return _build_data_root_context(data_root, installation, SOURCE_DEFAULT_DATA_ROOT)


# --------------------------------------------------------------------------
# Process-wide context
# --------------------------------------------------------------------------

_lock = threading.Lock()
_resolved = False
_context: Optional[ExecutionContext] = None
_error: Optional[ContextResolutionError] = None


def _ensure_resolved() -> None:
    global _resolved, _context, _error
    with _lock:
        if _resolved:
            return
        try:
            _context, _error = resolve_context(), None
        except ContextResolutionError as exc:
            _context, _error = None, exc
        _resolved = True


def current_context() -> ExecutionContext:
    """The context of this process; raises ContextResolutionError if none."""
    _ensure_resolved()
    if _context is None:
        assert _error is not None
        raise _error
    return _context


def current_context_or_none() -> Optional[ExecutionContext]:
    _ensure_resolved()
    return _context


def current_context_error() -> Optional[ContextResolutionError]:
    _ensure_resolved()
    return _error


def reset_context_for_testing(context: Optional[ExecutionContext] = None) -> None:
    """Replace (or clear, to force re-resolution) the process-wide context.
    Only tests use this."""
    global _resolved, _context, _error
    with _lock:
        _context, _error = context, None
        _resolved = context is not None

# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Public default resources shipped inside the package.

This is the one list of files that are distributed with the package. The
repository's tracked ``lab/`` files remain the working copies used by a Source
Checkout; the copies in ``network_lab_mcp/defaults`` are what a package
installation seeds from, and a test keeps both byte-identical. Only the files
named here are ever packaged (an explicit allowlist, never a glob).
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from typing import Optional

DEFAULTS_PACKAGE = "network_lab_mcp.defaults"


@dataclass(frozen=True)
class PublicDefault:
    package_file: str  # file name inside network_lab_mcp/defaults
    lab_path: str  # path relative to a lab root (and to lab/ in the repository)
    seeded: bool  # copied into a new data root


PUBLIC_DEFAULTS: tuple[PublicDefault, ...] = (
    PublicDefault("principles.yaml", "principles.yaml", False),
    PublicDefault("settings.example.yaml", "settings.example.yaml", False),
    PublicDefault("topology_sample_lab.yaml", "topologies/sample_lab.yaml", True),
    PublicDefault("access_info_sample_lab.yaml", "access-info/sample_lab.yaml", True),
    PublicDefault("scenario_getting_started.yaml", "scenarios/getting_started.yaml", True),
    PublicDefault("reference_cisco_platform_guidance.yaml", "references/cisco_platform_guidance.yaml", True),
)

# Defaults that hold credentials-shaped data are created owner-only like any
# other private access-info.
PRIVATE_LAB_DIRECTORIES = ("access-info",)

# Directories of a lab root (see lab._DEFINITION_DIRECTORIES).
LAB_DIRECTORIES = ("topologies", "access-info", "scenarios", "references")


def default_bytes(package_file: str) -> bytes:
    return resources.files(DEFAULTS_PACKAGE).joinpath(package_file).read_bytes()


def find_default(lab_path: str) -> Optional[PublicDefault]:
    for item in PUBLIC_DEFAULTS:
        if item.lab_path == lab_path:
            return item
    return None


def seeded_defaults() -> tuple[PublicDefault, ...]:
    return tuple(item for item in PUBLIC_DEFAULTS if item.seeded)


def public_default_lab_paths() -> frozenset[str]:
    return frozenset(item.lab_path for item in PUBLIC_DEFAULTS)

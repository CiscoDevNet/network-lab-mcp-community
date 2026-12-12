# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Run any command inside a fresh isolation root.

    python tests/isolated_run.py [--root DIR] [--keep] -- COMMAND [ARGS...]

The command sees a scrubbed environment (HOME, XDG_*, TMUX_TMPDIR, TMPDIR,
PIPX_* all inside the root; TMUX, NETWORK_LAB_HOME and friends removed) and every
Python child it starts installs the guard. The root is removed afterwards
unless --keep is given.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import isolation_guard as guard  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument(
        "--pythonpath", action="append", default=[],
        help="a directory to put on PYTHONPATH after the guard's own (any inherited PYTHONPATH is discarded)",
    )
    parser.add_argument(
        "--private-tmux-dir", metavar="PARENT:PREFIX",
        help="also accept tmux socket directories that are private directories of this user directly inside PARENT named "
        "PREFIX* (for a suite under examination that creates its own disposable tmux directory there)",
    )
    parser.add_argument("--no-bytecode", action="store_true", help="do not write .pyc files (keeps a checkout under test untouched)")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    ns = parser.parse_args(argv)
    command = ns.command[1:] if ns.command[:1] == ["--"] else ns.command
    if not command:
        parser.error("a command is required")
    created = ns.root is None
    root = guard.new_root() if created else Path(ns.root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    env = guard.environment(root)
    env["PYTHONPATH"] = os.pathsep.join([str(HERE / "isolation_site"), *ns.pythonpath])
    if ns.private_tmux_dir:
        env[guard.PRIVATE_TMUX_DIR_ENV] = ns.private_tmux_dir
    if ns.no_bytecode:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        return subprocess.call(command, env=env)
    finally:
        if created and not ns.keep:  # only a root this launcher created is ever removed
            guard.stop_tmux_servers_in(root)
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

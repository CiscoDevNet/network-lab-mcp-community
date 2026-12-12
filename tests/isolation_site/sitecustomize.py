# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Installs the test isolation guard in a Python child process when the
launcher put this directory on PYTHONPATH (see tests/isolation_guard.py)."""

import os
import sys

if os.environ.get("NETWORK_LAB_TEST_ISOLATION_ROOT"):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import isolation_guard  # noqa: E402

    isolation_guard.install_from_environment()

#!/usr/bin/env bash
# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
# Human-facing entry point for the Network Lab CLI.
#
# This launches the IOS XR-compatible Network Lab CLI: a human configuration
# and control plane for lab/settings.yaml and lab/topologies/*.yaml, using a
# candidate -> commit model. It does not speak the MCP stdio protocol and is
# not registered with Claude Code -- see README.md and docs/cli_reference.md.
#
# Equivalent to the `network-lab` command installed by ./install.sh or by a
# package install; kept for existing habits. It needs the package importable by
# python3 (for example from an activated .venv).
set -euo pipefail

exec python3 -m network_lab_mcp.cli.main "$@"

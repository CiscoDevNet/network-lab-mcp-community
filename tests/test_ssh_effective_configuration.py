# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""What OpenSSH itself resolves for a connection started through the isolated
wrapper. `ssh -G` prints the effective configuration without connecting, so this
reads no real configuration, key or known_hosts file and reaches no host: it shows
that every file OpenSSH would use is inside the sandbox, that no agent, proxy or
control socket is in play, and that the real user's ~/.ssh is not consulted."""

from __future__ import annotations

import os
import pwd
import subprocess
from pathlib import Path

import pytest

from network_lab_mcp import ssh_isolation as iso
from hostkey_support import make_real_runtime, real_binaries_available

pytestmark = pytest.mark.skipif(not real_binaries_available(), reason="OpenSSH binaries unavailable")


def effective(rt, *extra: str) -> dict:
    result = subprocess.run(
        [rt.wrapper("ssh"), *iso.required_ssh_args(rt), "-o", "StrictHostKeyChecking=yes", *extra, "-G", "labuser@192.0.2.10"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    values: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        values.setdefault(key, []).append(value)
    return values


@pytest.fixture
def runtime(tmp_path):
    rt = make_real_runtime(tmp_path)
    yield rt
    iso.uninstall_for_tests()


def test_every_file_ssh_would_use_is_inside_the_sandbox(runtime):
    values = effective(runtime)
    sandbox = Path(runtime.sandbox).resolve()
    used = []
    for key in ("identityfile", "userknownhostsfile", "globalknownhostsfile"):
        for entry in values[key]:
            used += [p.strip('"') for p in entry.split()]
    assert used, values
    for path in used:
        assert Path(os.path.realpath(path)).is_relative_to(sandbox), (path, sandbox)
    assert set(values["identityfile"]) == {runtime.identity}  # (listed once for the config file and once for -i)
    assert values["globalknownhostsfile"] == [runtime.global_known_hosts]
    assert sorted(values["userknownhostsfile"][0].replace('"', "").split()) == sorted([runtime.product_known_hosts, runtime.known_hosts])


def test_no_agent_proxy_control_socket_or_forwarding_is_in_effect(runtime):
    values = effective(runtime)
    assert values["identityagent"] == ["none"]
    assert values["identitiesonly"] == ["yes"]
    assert values.get("controlpath", ["none"]) == ["none"] and values["controlmaster"] == ["false"]  # (-G omits an unset path)
    assert values["forwardagent"] == ["no"] and values["forwardx11"] == ["no"]
    assert "proxycommand" not in values and "proxyjump" not in values
    assert values["stricthostkeychecking"] == ["true"]


def test_nothing_resolves_into_the_real_users_ssh_directory(runtime):
    real_dir = os.path.realpath(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".ssh"))
    text = "\n".join(f"{k} {v}" for k, vs in effective(runtime).items() for v in vs)
    assert real_dir not in text
    assert "/.ssh" not in text.replace(str(Path(runtime.sandbox)), "")


def test_the_wrapper_refuses_to_run_without_the_isolated_configuration(runtime):
    for args in (["labuser@192.0.2.10", "-G"], ["-F", "/dev/null", "-G", "labuser@192.0.2.10"]):
        result = subprocess.run([runtime.wrapper("ssh"), *args], capture_output=True, text=True, timeout=30)
        assert result.returncode != 0 and "refused" in result.stderr, result

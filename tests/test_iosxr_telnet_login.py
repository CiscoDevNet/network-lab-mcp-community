# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""IOS XR Telnet login: Discovery `_login()` and the managed Telnet
authentication. IOS XR over Telnet prints "User Access Verification" and
"Username:" before "Password:" and ends at "RP/0/RP0/CPU0:<host>#".

Fake logins are script files run in the isolated tmux socket (never a real
device); addresses are RFC 5737 documentation addresses and credentials are
sentinels."""

from __future__ import annotations

import pytest

from network_lab_mcp import discovery, terminal

_USER = "SENTINEL_XR_USERNAME_XYZ"
_PASS = "SENTINEL_XR_PASSWORD_XYZ"
_XR = "RP/0/RP0/CPU0:R5#"


def _cfg(transport="telnet", **kw):
    cfg = {"type": "iosxr", "transport": transport, "address": "192.0.2.50", "username": _USER, "password": _PASS}
    cfg.update(kw)
    return cfg


@pytest.fixture(autouse=True)
def _isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal, "LOGS_ROOT", tmp_path / "logs" / "terminal")
    monkeypatch.setattr(discovery, "LOGIN_TIMEOUT_SECONDS", 4)
    monkeypatch.setattr(terminal, "_MANAGED_LOGIN_TIMEOUT_SECONDS", 4)
    monkeypatch.setattr(terminal, "_MANAGED_AUTH_SETTLE_TIMEOUT_SECONDS", 4)
    yield
    for device_id in terminal.list_discovery_device_ids():
        terminal.close_bootstrap_terminal(device_id)
    for session in terminal.list_device_sessions():
        terminal.close_device_terminal(session["device"])


def _script(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)
    return ["bash", str(path)]


_BANNER = 'echo "User Access Verification"\necho\n'
_ASK_USER = 'printf "Username: "\nread u\n'
_ASK_PASS = 'stty -echo\nprintf "Password: "\nread x\nstty echo\necho\n'


def _use(monkeypatch, command, transport="telnet"):
    monkeypatch.setattr(terminal, "_build_transport_command", lambda config, **kw: (transport, command))


def _track_secrets(monkeypatch):
    sent = []
    real = terminal.send_secret_to_bootstrap
    monkeypatch.setattr(terminal, "send_secret_to_bootstrap", lambda d, s: (sent.append(s), real(d, s))[1])
    return sent


def _track_managed(monkeypatch):
    sent = []
    real = terminal._send_secret_text
    monkeypatch.setattr(terminal, "_send_secret_text", lambda s, t: (sent.append(t), real(s, t))[1])
    return sent


# ----------------------------- Discovery -----------------------------

def test_discovery_telnet_username_password_prompt(tmp_path, monkeypatch):
    _use(monkeypatch, _script(tmp_path, "ok.sh", _BANNER + _ASK_USER + _ASK_PASS + f"echo '{_XR}'\nsleep 5"))
    sent = _track_secrets(monkeypatch)
    assert discovery._login("R5", _cfg()) == "R5"
    assert sent == [_USER, _PASS]  # each exactly once


def test_discovery_telnet_password_only_still_works(tmp_path, monkeypatch):
    _use(monkeypatch, _script(tmp_path, "po.sh", _ASK_PASS + f"echo '{_XR}'\nsleep 5"))
    sent = _track_secrets(monkeypatch)
    assert discovery._login("R5", _cfg()) == "R5"
    assert sent == [_PASS]


def test_discovery_telnet_username_not_configured_fails_closed(tmp_path, monkeypatch):
    _use(monkeypatch, _script(tmp_path, "nu.sh", _BANNER + _ASK_USER + "sleep 5"))
    sent = _track_secrets(monkeypatch)
    cfg = _cfg()
    del cfg["username"]
    with pytest.raises(discovery.DeviceCollectionError, match="username"):
        discovery._login("R5", cfg)
    assert sent == []


def test_discovery_telnet_username_requested_again_is_not_answered_twice(tmp_path, monkeypatch):
    body = _BANNER + _ASK_USER + 'echo\nprintf "Username: "\nsleep 6'
    _use(monkeypatch, _script(tmp_path, "ur.sh", body))
    sent = _track_secrets(monkeypatch)
    with pytest.raises(discovery.DeviceCollectionError) as exc:
        discovery._login("R5", _cfg())
    assert sent == [_USER]
    assert _USER not in str(exc.value) and _PASS not in str(exc.value)


def test_discovery_telnet_password_rejected_is_not_resent(tmp_path, monkeypatch):
    body = _BANNER + _ASK_USER + _ASK_PASS + 'printf "\\nPassword: "\nsleep 6'
    _use(monkeypatch, _script(tmp_path, "pr.sh", body))
    sent = _track_secrets(monkeypatch)
    with pytest.raises(terminal.TerminalError) as exc:
        discovery._login("R5", _cfg())
    assert sent == [_USER, _PASS]
    assert _PASS not in str(exc.value)


def test_discovery_ssh_password_flow_unchanged(tmp_path, monkeypatch):
    _use(monkeypatch, _script(tmp_path, "ssh.sh", _ASK_PASS + f"echo '{_XR}'\nsleep 5"), transport="ssh")
    sent = _track_secrets(monkeypatch)
    assert discovery._login("R5", _cfg("ssh")) == "R5"
    assert sent == [_PASS]


def test_discovery_ssh_unexpected_username_prompt_sends_nothing(tmp_path, monkeypatch):
    _use(monkeypatch, _script(tmp_path, "ssh_u.sh", _ASK_USER + "sleep 6"), transport="ssh")
    sent = _track_secrets(monkeypatch)
    with pytest.raises(terminal.TerminalError, match="Timed out"):
        discovery._login("R5", _cfg("ssh"))
    assert sent == []


# ------------------------- Managed Terminal --------------------------

def test_managed_telnet_iosxr_prompt_completes_authentication(tmp_path, monkeypatch):
    _use(monkeypatch, _script(tmp_path, "m_ok.sh", _BANNER + _ASK_USER + _ASK_PASS + f"echo '{_XR}'\nsleep 8"))
    sent = _track_managed(monkeypatch)
    result = terminal.open_device_terminal("R5", _cfg())
    assert result["transport"] == "telnet"
    assert sent == [_USER, _PASS]
    assert _XR in terminal.capture_device_terminal_view("R5").pane_text


def test_managed_telnet_xr_prompt_requires_iosxr_device_type(tmp_path, monkeypatch):
    _use(monkeypatch, _script(tmp_path, "m_t.sh", _BANNER + _ASK_USER + _ASK_PASS + f"echo '{_XR}'\nsleep 8"))
    cfg = _cfg()
    cfg["type"] = "iosxe"
    with pytest.raises(terminal.TerminalError, match="did not reach a device prompt"):
        terminal.open_device_terminal("R5", cfg)


def test_managed_telnet_iosxr_password_rejected_fails_closed_and_sends_once(tmp_path, monkeypatch):
    body = _BANNER + _ASK_USER + _ASK_PASS + 'printf "\\nPassword: "\nsleep 8'
    _use(monkeypatch, _script(tmp_path, "m_rej.sh", body))
    sent = _track_managed(monkeypatch)
    with pytest.raises(terminal.TerminalError, match="password rejected") as exc:
        terminal.open_device_terminal("R5", _cfg())
    assert sent == [_USER, _PASS]
    assert _PASS not in str(exc.value) and _USER not in str(exc.value)

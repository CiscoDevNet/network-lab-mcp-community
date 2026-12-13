# SPDX-License-Identifier: Apache-2.0
"""The observation used by the "nothing was sent" authentication tests must
itself be able to tell the difference. Negative controls: a real PTY feeds the
fake receiver with no input / a line / an empty line / a partial line / control
characters, and the recorded outcome has to differ for each. A mutated product
that does answer an unattributable prompt has to be caught end to end."""

from __future__ import annotations

import os
import select
import subprocess
import time
from types import SimpleNamespace

import pytest

from network_lab_mcp import terminal
from tests import authentication_observer as observer
from tests.test_jump_authentication import _cfg, _fake, _iso  # noqa: F401 (autouse fixture)

EOT = b"\x04"  # the terminal's end-of-file character


def _run_receiver(tmp_path, script_body: str, payload: bytes | None) -> None:
    """Run a fake receiver on a real PTY. `payload` is typed after the prompt
    appeared; the master side is then closed (the pane being torn down)."""
    script = tmp_path / "receiver.sh"
    script.write_text("#!/usr/bin/env bash\n" + observer.RECEIVER_HEADER + 'printf "prompt: "\n' + script_body)
    master, slave = os.openpty()
    proc = subprocess.Popen(["bash", str(script)], stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    try:
        seen = b""
        deadline = time.monotonic() + 10
        while b"prompt: " not in seen and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                seen += os.read(master, 1024)
        assert b"prompt: " in seen, "the fake receiver never reached its prompt"
        if payload:
            os.write(master, payload)
            time.sleep(0.3)  # let the receiver consume it before the terminal goes away
    finally:
        os.close(master)
    proc.wait(timeout=10)


CASES = {
    # ^D on an empty line: read() sees end-of-input, the receiver keeps running
    "nothing-then-eof": (EOT, [], True),
    # the terminal hangs up: the receiver is killed by SIGHUP before it can record anything
    "hang-up": (None, [], False),
    "complete-line": (b"SECRET\n", [("x", "line", b"SECRET")], False),
    "empty-line": (b"\n", [("x", "line", b"")], False),
    "partial-line": (b"SEC" + EOT + EOT, [("x", "partial", b"SEC")], False),
    "control-c": (b"\x03\n", [("x", "line", b"\x03")], False),
    "control-z": (b"\x1a\n", [("x", "line", b"\x1a")], False),
    "control-backslash": (b"\x1c\n", [("x", "line", b"\x1c")], False),
}


@pytest.mark.parametrize("name", CASES)
def test_observer_tells_every_kind_of_input_from_end_of_input(tmp_path, name):
    payload, expected, eof = CASES[name]
    _run_receiver(tmp_path, observer.receive(tmp_path), payload)
    assert observer.received(tmp_path) == expected
    assert observer.eof_seen(tmp_path) is eof


def test_the_unconditional_echo_pattern_cannot_tell_them_apart(tmp_path):
    """Why the old observation was replaced: `read a; echo $a >> got.txt` writes
    the same file for 'the input ended' and for 'an empty line arrived'. (When the
    pane is torn down, which of EOF and SIGHUP reaches the shell first is a race;
    that race is what made the old tests fail now and then.)"""
    legacy = f"read a; echo $a >> {tmp_path}/got.txt\n"
    eof_dir, line_dir = tmp_path / "eof", tmp_path / "line"
    eof_dir.mkdir()
    line_dir.mkdir()
    _run_receiver(eof_dir, legacy.replace(str(tmp_path), str(eof_dir)), EOT)
    _run_receiver(line_dir, legacy.replace(str(tmp_path), str(line_dir)), b"\n")
    assert (eof_dir / "got.txt").read_bytes() == (line_dir / "got.txt").read_bytes() == b"\n"


def test_send_recorder_sees_typing_only_after_the_gate_is_released(monkeypatch):
    issued: list[list[str]] = []
    fake = SimpleNamespace(
        _run_unguarded=lambda args, *a, **k: issued.append(list(args)),
        _tmux_exec=lambda args, *a, **k: issued.append(list(args)),
        _release_launch_gate=lambda pane: issued.append(["release", pane]),
    )
    recorder = observer.SendRecorder(fake, monkeypatch)
    fake._run_unguarded(["send-keys", "-t", "%1", "--", "Enter"])  # before release: not counted
    fake._release_launch_gate("%1")
    for command in ("list-panes", "send-keys", "load-buffer", "paste-buffer", "capture-pane"):
        (fake._tmux_exec if command.endswith("buffer") else fake._run_unguarded)([command, "-t", "%1"])
    assert recorder.calls == ["send-keys", "load-buffer", "paste-buffer"]


def test_a_product_that_answers_an_unattributable_prompt_is_caught(tmp_path, monkeypatch):
    """Mutation: pretend every prompt is the jump hop's. The product then sends the
    jump password; the sending side and the receiving side must both notice."""
    _fake(tmp_path, monkeypatch, "printf 'Password: '\n" + observer.receive(tmp_path, "jump") + "sleep 5\n")
    sent = observer.SendRecorder(terminal, monkeypatch)
    monkeypatch.setattr(terminal, "_classify_proxyjump_prompt", lambda config, line: "jump")
    try:
        terminal.open_device_terminal("PJ", _cfg())
    except terminal.TerminalError:
        pass
    assert {"load-buffer", "paste-buffer", "send-keys"} <= set(sent.calls)
    assert observer.received(tmp_path)[0] == ("jump", "line", b"JUMP-SENTINEL")

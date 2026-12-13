# SPDX-License-Identifier: Apache-2.0
"""Observation of what a fake device's terminal actually receives.

A fake login prompt that runs `read a; echo $a >> got.txt` cannot tell input
from end-of-input: when the pane is torn down while `read` waits, `read` fails
(EOF/EIO), the unconditional `echo` still runs and writes an empty line, and the
file looks as if "something was sent". `receive()` records only what really
arrived, and records the three outcomes separately:

* a complete line (including an empty one)  -> `input.log`  ("line")
* bytes received before the input ended     -> `input.log`  ("partial")
* nothing at all (EOF / hang-up)            -> `eof.log`    (not input)

The terminal is configured by `RECEIVER_HEADER` so control characters reach
`read` as ordinary bytes (`-isig`) instead of being turned into a signal that
would kill the fake silently. Bytes are stored as hex, so no value (a
password, an empty line, a control character) is lost or interpreted by the
shell. The receiver never stores the text of what it received.

The receiving side is half of the evidence. The sending side is the other half:
see `SendRecorder`.
"""

from __future__ import annotations

from pathlib import Path

# `-echo` keeps typed text out of the pane; `-isig` makes ^C ^\ ^Z ordinary bytes.
RECEIVER_HEADER = "stty -echo -isig\n"

INPUT_LOG = "input.log"
EOF_LOG = "eof.log"


def receive(tmp_path: Path, name: str = "x") -> str:
    """Bash fragment: read one line from the terminal and classify what came."""
    inputs, eofs = tmp_path / INPUT_LOG, tmp_path / EOF_LOG
    return (
        "IFS= read -r _a; _rc=$?\n"
        'if [ "$_rc" -eq 0 ]; then _kind=line; elif [ -n "$_a" ]; then _kind=partial; else _kind=eof; fi\n'
        'if [ "$_kind" = eof ]; then\n'
        f"  echo {name} >> {eofs}\n"
        "else\n"
        f'  printf "{name} %s %s\\n" "$_kind" "$(printf %s "$_a" | od -An -v -tx1 | tr -d " \\n")" >> {inputs}\n'
        "fi\n"
    )


def received(tmp_path: Path) -> list[tuple[str, str, bytes]]:
    """Everything that really arrived, as (name, "line"|"partial", bytes)."""
    path = tmp_path / INPUT_LOG
    if not path.exists():
        return []
    rows = []
    for text in path.read_text().splitlines():
        name, kind, *hexed = text.split(" ")
        rows.append((name, kind, bytes.fromhex("".join(hexed))))
    return rows


def eof_seen(tmp_path: Path) -> bool:
    return (tmp_path / EOF_LOG).exists()


class SendRecorder:
    """Records every tmux call that could type into a pane, after the managed
    launch gate has been released (the release itself is a single Enter that
    reaches only the start-gate `read`, never the device)."""

    TYPING = ("send-keys", "paste-buffer", "load-buffer")

    def __init__(self, terminal, monkeypatch):
        self.calls: list[str] = []
        self._released = False
        self._monkeypatch = monkeypatch
        self._terminal = terminal
        # _run() reaches tmux through _run_unguarded(); _tmux_exec() carries the buffer commands.
        for name in ("_run_unguarded", "_tmux_exec"):
            self._wrap(name)
        original_release = terminal._release_launch_gate

        def release(pane_id):
            original_release(pane_id)
            self._released = True

        monkeypatch.setattr(terminal, "_release_launch_gate", release)

    def _note(self, args):
        if self._released and args and args[0] in self.TYPING:
            self.calls.append(args[0])

    def _wrap(self, name):
        original = getattr(self._terminal, name)

        def wrapper(args, *a, **k):
            self._note(args)
            return original(args, *a, **k)

        self._monkeypatch.setattr(self._terminal, name, wrapper)

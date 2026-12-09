# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Streaming raw-terminal-bytes -> analysis text conversion for Terminal
Recording (docs/terminal_recording_design.md, section 8).

Not a terminal emulator: control sequences are removed, never interpreted.
All state (UTF-8 decoder, newline runs, escape-sequence parser) lives in the
converter, so output and counters are independent of how the input is
chunked."""

from __future__ import annotations

import codecs
import threading

CSI_MAX = 256
STRING_MAX = 4096

_local = threading.local()


def _count_decode_error(exc):
    if isinstance(exc, UnicodeDecodeError):
        owner = getattr(_local, "owner", None)
        if owner is not None:
            owner.decode_errors += 1
        return ("�", exc.end)
    raise exc


codecs.register_error("nlm_recording_count", _count_decode_error)


class TextConverter:
    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("nlm_recording_count")
        self.decode_errors = 0
        self.newlines = 0
        self.backspaces = 0
        self.sequences = 0
        self.control_chars = 0
        self.incomplete = 0
        self._cr_run = 0
        self._after_lf = False
        self._mode: str | None = None  # None | "esc" | "csi" | "escint" | "str"
        self._buf: list[str] = []
        self._str_esc = False

    # -- public -------------------------------------------------------
    def feed(self, data: bytes, final: bool = False) -> bytes:
        _local.owner = self
        try:
            text = self._decoder.decode(data, final)
        finally:
            _local.owner = None
        out: list[str] = []
        for ch in text:
            self._char(ch, out)
        if final:
            self._finish(out)
        return "".join(out).encode("utf-8")

    def warnings(self) -> list[dict]:
        found = []
        if self.decode_errors:
            found.append({"code": "TEXT_DECODE_REPLACEMENT", "count": self.decode_errors})
        if self.newlines:
            found.append({"code": "TEXT_NEWLINE_NORMALIZED", "count": self.newlines})
        if self.backspaces:
            found.append({"code": "TEXT_BACKSPACE_REMOVED", "count": self.backspaces})
        if self.sequences or self.control_chars:
            found.append(
                {
                    "code": "TEXT_CONTROL_SEQUENCE_REMOVED",
                    "sequences": self.sequences,
                    "control_chars": self.control_chars,
                }
            )
        if self.incomplete:
            found.append({"code": "TEXT_INCOMPLETE_SEQUENCE", "count": self.incomplete})
        return found

    # -- internals ----------------------------------------------------
    def _char(self, ch: str, out: list[str]) -> None:
        if self._mode is not None:
            self._seq_char(ch, out)
        else:
            self._normal(ch, out)

    def _flush_cr(self, out: list[str]) -> None:
        count = self._cr_run
        if not count:
            return
        self._cr_run = 0
        if self._after_lf:  # LFCR: one CR directly after an LF belongs to it
            count -= 1
            self.newlines += 1
        if count:
            out.append("\n" * count)
            self.newlines += count
        self._after_lf = False

    def _emit(self, ch: str, out: list[str]) -> None:
        self._flush_cr(out)
        out.append(ch)
        self._after_lf = False

    def _normal(self, ch: str, out: list[str]) -> None:
        if ch == "\r":
            self._cr_run += 1
        elif ch == "\n":
            if self._cr_run > 1:
                self.newlines += 1
            self._cr_run = 0
            out.append("\n")
            self._after_lf = True
        elif ch == "\x1b":
            self._mode = "esc"
            self._buf = []
        elif ch == "\x08":
            self.backspaces += 1
        elif ch == "\t":
            self._emit(ch, out)
        elif ch < " " or ch == "\x7f":
            self.control_chars += 1
        else:
            self._emit(ch, out)

    def _abort(self, out: list[str], trigger: str | None, prefix: str = "") -> None:
        """Drop only the introducer; re-process the buffered body (and the
        offending character) as ordinary input."""
        body = self._buf
        self._mode = None
        self._buf = []
        self._str_esc = False
        self.incomplete += 1
        for ch in prefix:
            self._char(ch, out)
        for ch in body:
            self._char(ch, out)
        if trigger is not None:
            self._char(trigger, out)

    def _complete(self) -> None:
        self.sequences += 1
        self._mode = None
        self._buf = []
        self._str_esc = False

    def _seq_char(self, ch: str, out: list[str]) -> None:
        mode = self._mode
        code = ord(ch)
        if mode == "esc":
            if ch == "[":
                self._mode = "csi"
            elif ch in "]PX^_":
                self._mode = "str"
                self._str_esc = False
            elif 0x20 <= code <= 0x2F:
                self._mode = "escint"
                self._buf = [ch]
            elif 0x30 <= code <= 0x7E:
                self._complete()
            else:
                self._abort(out, ch)
        elif mode == "escint":
            if 0x20 <= code <= 0x2F:
                self._buf.append(ch)
                if len(self._buf) > CSI_MAX:
                    self._abort(out, None)
            elif 0x30 <= code <= 0x7E:
                self._complete()
            else:
                self._abort(out, ch)
        elif mode == "csi":
            if 0x20 <= code <= 0x3F:
                self._buf.append(ch)
                if len(self._buf) > CSI_MAX:
                    self._abort(out, None)
            elif 0x40 <= code <= 0x7E:
                self._complete()
            else:
                self._abort(out, ch)
        else:  # "str"
            if self._str_esc:
                if ch == "\\":
                    self._complete()
                else:
                    self._abort(out, None)  # body first, then the ESC + ch that interrupted it
                    self._char("\x1b", out)
                    self._char(ch, out)
            elif ch == "\x07":
                self._complete()
            elif ch == "\x1b":
                self._str_esc = True
            else:
                self._buf.append(ch)
                if len(self._buf) > STRING_MAX:
                    self._abort(out, None)

    def _finish(self, out: list[str]) -> None:
        if self._mode is not None:
            pending_esc = self._mode == "str" and self._str_esc
            self._abort(out, None)
            if pending_esc:
                self.control_chars += 1
        self._flush_cr(out)

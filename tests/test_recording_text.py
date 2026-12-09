# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Terminal Recording text conversion (design section 8)."""

from __future__ import annotations

import random

import pytest

from network_lab_mcp import recording_text
from network_lab_mcp.recording_text import TextConverter


def convert(data: bytes, chunk: int | None = None):
    conv = TextConverter()
    pieces = [data] if chunk is None else [data[i:i + chunk] for i in range(0, len(data), chunk)]
    out = b"".join(conv.feed(p) for p in pieces) + conv.feed(b"", True)
    return out, conv


NEWLINE_CASES = [
    (b"A\r\nB", b"A\nB"), (b"A\r\r\nB", b"A\nB"), (b"A\n\rB", b"A\nB"), (b"A\rB", b"A\nB"),
    (b"A\r\n\r\nB", b"A\n\nB"), (b"A\n\nB", b"A\n\nB"), (b"A\n\r\nB", b"A\n\nB"),
    (b"A\n\r\n\rB", b"A\n\nB"), (b"A\n\r\n\r", b"A\n\n"), (b"A\r\rB", b"A\n\nB"), (b"A", b"A"),
]


@pytest.mark.parametrize("raw,expected", NEWLINE_CASES)
def test_newline_rules_for_every_chunk_size(raw, expected):
    for chunk in [None] + list(range(1, len(raw) + 1)):
        assert convert(raw, chunk)[0] == expected, (raw, chunk)


def test_no_trailing_newline_added_and_blank_lines_kept():
    assert convert(b"a\n\n\nb")[0] == b"a\n\n\nb"
    assert convert(b"x ")[0] == b"x "


def test_tabs_indent_trailing_spaces_kept():
    assert convert(b"  \tint x  \n")[0] == b"  \tint x  \n"


def test_ansi_csi_osc_removed_with_counts():
    out, conv = convert(b"\x1b[1;32mgreen\x1b[0m \x1b]0;title\x07done\x1b]2;t2\x1b\\!")
    assert out == b"green done!"
    assert conv.sequences == 4


def test_other_escape_sequences_and_controls():
    out, conv = convert(b"a\x1b(Bb\x1b=c\x07d\x00e\x7ff")
    assert out == b"abcdef"
    assert conv.control_chars == 3


def test_backspace_removed_and_counted():
    out, conv = convert(b"ab\x08\x08cd")
    assert out == b"abcd" and conv.backspaces == 2
    assert {"code": "TEXT_BACKSPACE_REMOVED", "count": 2} in conv.warnings()


def test_invalid_utf8_replaced_and_real_fffd_not_counted():
    out, conv = convert("ok � real".encode() + b" bad\xff\xfe end")
    assert out.decode() == "ok � real bad�� end"
    assert conv.decode_errors == 2


def test_multibyte_split_across_chunks():
    data = "日本語のconfig\r\n".encode()
    for chunk in range(1, len(data)):
        assert convert(data, chunk)[0] == "日本語のconfig\n".encode()


def test_truncated_multibyte_at_end_is_counted():
    out, conv = convert("あ".encode()[:2])
    assert out == "�".encode() and conv.decode_errors == 1


def test_incomplete_sequences_keep_following_text():
    out, conv = convert(b"keep\x1b[12\x01 and more text")
    assert out == b"keep12 and more text" and conv.incomplete == 1
    out, conv = convert(b"x\x1b]0;never terminated")
    assert out == b"x0;never terminated"
    assert conv.incomplete == 1
    out, conv = convert(b"tail\x1b")
    assert out == b"tail" and conv.incomplete == 1


def test_overlong_sequences_are_bounded():
    out, conv = convert(b"a\x1b[" + b"1" * 1000 + b"mTEXT")
    assert out.endswith(b"TEXT") and conv.incomplete >= 1
    big = b"b\x1b]0;" + b"z" * 20000 + b"\x07tail"
    out, conv = convert(big)
    assert out.endswith(b"tail") and conv.incomplete >= 1
    assert len(conv._buf) <= recording_text.STRING_MAX + 1


def test_random_input_is_chunk_invariant():
    rng = random.Random(7)
    alphabet = [b"a", b"\r", b"\n", b"\x1b", b"[", b"]", b"m", b"\x07", b"\x08", "あ".encode(), b"\xff", b";", b"1", b"\\"]
    for _ in range(300):
        data = b"".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        whole, conv = convert(data)
        for chunk in (1, 2, 3, 5):
            piece, conv2 = convert(data, chunk)
            assert piece == whole and conv2.warnings() == conv.warnings(), (data, chunk)


def test_config_like_text_with_crcrlf():
    lines = [f"interface TenGigE0/0/0/{i}\r\r\n description link {i}\r\r\n!\r\r\n" for i in range(1500)]
    raw = "".join(lines).encode()
    out, conv = convert(raw, 4093)
    assert out.decode().splitlines()[:3] == ["interface TenGigE0/0/0/0", " description link 0", "!"]
    assert len(out.decode().splitlines()) == 4500
    assert convert(raw)[0] == out

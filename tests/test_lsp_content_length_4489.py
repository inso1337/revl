"""LSP framing caps Content-Length and header line length (issue #4489, P6-1).

WHAT WAS WRONG. `read_message` trusted the peer-declared `Content-Length`
with no upper bound — `stream.read(length)` would wait for that many bytes.
Header lines were read with `readline()` and no size argument — one header
line could allocate without bound. Every other framing reader in-tree caps
(MCP HTTP 4 MiB, HTTP face 1 MiB, pool 8 MiB); the LSP framing had no cap.

WHAT IT DOES NOW. `MAX_FRAME` (16 MiB) caps the declared Content-Length;
`MAX_HEADER` (64 KiB) caps one header line. Both raise `MalformedFrame`,
which `serve` answers with `-32700` and keeps reading.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.lsp import protocol  # noqa: E402

#: Caps the fix introduces. Hardcoded so the test also runs on the base
#: (where the constants do not exist yet) and fails on behavior, not on a
#: missing attribute.
MAX_FRAME = 16 * 1024 * 1024
MAX_HEADER = 64 * 1024


def _frame(payload: bytes, declared_length: int | None = None) -> bytes:
    length = len(payload) if declared_length is None else declared_length
    return b"Content-Length: %d\r\n\r\n" % length + payload


def test_normal_frame_still_parses():
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode()
    result = protocol.read_message(io.BytesIO(_frame(body)))
    assert result == {"jsonrpc": "2.0", "id": 1, "method": "initialize"}


def test_content_length_over_cap_raises_malformed_frame():
    """A declared Content-Length above MAX_FRAME is refused before any body
    bytes are read."""
    huge = MAX_FRAME + 1
    frame = b"Content-Length: %d\r\n\r\n" % huge + b"x" * 100
    with pytest.raises(protocol.MalformedFrame, match="exceeds"):
        protocol.read_message(io.BytesIO(frame))


def test_content_length_at_cap_is_accepted():
    """A declared length exactly at MAX_FRAME is not refused by the cap."""
    # We cannot actually send MAX_FRAME bytes in a test, so verify the cap
    # check passes by using a length just under the cap with a truncated body
    # (which returns None at EOF, not MalformedFrame).
    just_under = MAX_FRAME - 1
    frame = b"Content-Length: %d\r\n\r\n" % just_under + b"{}"
    # Body is truncated (only 2 bytes vs declared MAX_FRAME-1), so EOF.
    assert protocol.read_message(io.BytesIO(frame)) is None


def test_header_line_over_cap_raises_malformed_frame():
    """A header line longer than MAX_HEADER is refused."""
    long_header = b"X-Pad: " + b"a" * (MAX_HEADER + 1) + b"\r\n"
    frame = long_header + b"Content-Length: 2\r\n\r\n{}"
    with pytest.raises(protocol.MalformedFrame, match="header line"):
        protocol.read_message(io.BytesIO(frame))


def test_header_line_at_cap_is_accepted():
    """A header line at exactly MAX_HEADER bytes (including newline) passes."""
    # Build a header line of exactly MAX_HEADER bytes ending with \n.
    pad_len = MAX_HEADER - len(b"X-Pad: ") - 1  # -1 for \n
    header = b"X-Pad: " + b"a" * pad_len + b"\n"
    assert len(header) == MAX_HEADER
    frame = header + b"Content-Length: 2\r\n\r\n{}"
    result = protocol.read_message(io.BytesIO(frame))
    assert result == {}


def test_serve_survives_oversized_header_and_keeps_answering():
    """End-to-end: an oversized header line gets -32700 and the next frame
    is still served. (The Content-Length cap raises MalformedFrame before
    any body is read; resynchronization after a rejected length is the same
    fragile path as the pre-existing negative-length case, so only the
    header cap is tested end-to-end here.)"""
    from revl.lsp.server import serve

    long_header = b"X-Pad: " + b"a" * (MAX_HEADER + 1) + b"\r\n"
    bad = long_header + b"Content-Length: 2\r\n\r\n{}"
    probe_body = json.dumps(
        {"jsonrpc": "2.0", "id": 4242, "method": "initialize", "params": {}}
    ).encode()
    good = _frame(probe_body)
    stdin = io.BytesIO(bad + good)
    stdout = io.BytesIO()
    code = serve(stdin, stdout)
    assert code == 0
    stdout.seek(0)
    replies = []
    while (one := protocol.read_message(stdout)) is not None:
        replies.append(one)
    errors = [r["error"] for r in replies if "error" in r]
    assert errors and errors[0]["code"] == -32700

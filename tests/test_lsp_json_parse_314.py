"""Framing-layer JSON parses survive huge-int ValueError and deep-nesting RecursionError (issue #314, P6-5 of #4489).

WHAT WAS WRONG. Three framing-layer `json.loads` calls caught only
`json.JSONDecodeError` (plus `UnicodeDecodeError` on the LSP side). Python
3.11+ raises `ValueError` — not `JSONDecodeError` — when an integer literal
exceeds the 4300-digit conversion limit, and `RecursionError` for deeply
nested arrays/objects. Either escaped the `except`:

- `lsp/protocol.py::read_message`: the exception propagated past
  `serve`'s `except protocol.MalformedFrame` (ValueError/RecursionError are
  not MalformedFrame) and killed the LSP server.
- `mcp/http_face.py` (two sites): the exception escaped the request handler.

WHAT IT DOES NOW. All three catch `(ValueError, RecursionError)` (LSP also
keeps `UnicodeDecodeError`). `JSONDecodeError` is a subclass of `ValueError`,
so malformed JSON still produces the same error response; huge-int and
deep-nesting inputs produce the same response instead of crashing.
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


def _frame(payload: bytes) -> bytes:
    return b"Content-Length: %d\r\n\r\n" % len(payload) + payload


# ------------------------------------------------------------- LSP protocol


def test_lsp_read_message_huge_int_raises_malformed_frame_not_value_error():
    """A 5000-digit integer in the body must become MalformedFrame, not an
    uncaught ValueError that kills the serve loop."""
    huge = b'{"jsonrpc":"2.0","id":1,"params":{"n":' + b"1" * 5000 + b"}}"
    with pytest.raises(protocol.MalformedFrame):
        protocol.read_message(io.BytesIO(_frame(huge)))


def test_lsp_read_message_deep_nesting_raises_malformed_frame_not_recursion_error():
    """10000 nested arrays must become MalformedFrame, not an uncaught
    RecursionError."""
    deep = b"[" * 10000 + b"]" * 10000
    with pytest.raises(protocol.MalformedFrame):
        protocol.read_message(io.BytesIO(_frame(deep)))


def test_lsp_read_message_malformed_json_still_raises_malformed_frame():
    """Ordinary malformed JSON still produces MalformedFrame."""
    with pytest.raises(protocol.MalformedFrame):
        protocol.read_message(io.BytesIO(_frame(b"{oops")))


def test_lsp_read_message_valid_json_still_parses():
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode()
    result = protocol.read_message(io.BytesIO(_frame(body)))
    assert result == {"jsonrpc": "2.0", "id": 1, "method": "initialize"}


def test_lsp_serve_survives_huge_int_and_keeps_answering():
    """End-to-end: a huge-int frame gets -32700 and the next request is served."""
    from revl.lsp.server import serve

    huge = b'{"jsonrpc":"2.0","id":1,"params":{"n":' + b"1" * 5000 + b"}}"
    probe = json.dumps(
        {"jsonrpc": "2.0", "id": 4242, "method": "initialize", "params": {}}
    ).encode()
    stdin = io.BytesIO(_frame(huge) + _frame(probe))
    stdout = io.BytesIO()
    code = serve(stdin, stdout)
    assert code == 0
    stdout.seek(0)
    replies = []
    while (one := protocol.read_message(stdout)) is not None:
        replies.append(one)
    errors = [r["error"] for r in replies if "error" in r]
    assert errors and errors[0]["code"] == -32700
    assert any(r.get("id") == 4242 and "result" in r for r in replies), (
        "server stopped answering after huge-int frame"
    )


def test_lsp_serve_survives_deep_nesting_and_keeps_answering():
    """End-to-end: a deep-nesting frame gets -32700 and the next request is served."""
    from revl.lsp.server import serve

    deep = b"[" * 10000 + b"]" * 10000
    probe = json.dumps(
        {"jsonrpc": "2.0", "id": 4242, "method": "initialize", "params": {}}
    ).encode()
    stdin = io.BytesIO(_frame(deep) + _frame(probe))
    stdout = io.BytesIO()
    code = serve(stdin, stdout)
    assert code == 0
    stdout.seek(0)
    replies = []
    while (one := protocol.read_message(stdout)) is not None:
        replies.append(one)
    errors = [r["error"] for r in replies if "error" in r]
    assert errors and errors[0]["code"] == -32700
    assert any(r.get("id") == 4242 and "result" in r for r in replies), (
        "server stopped answering after deep-nesting frame"
    )


# ------------------------------------------------------------- HTTP face


def test_http_face_body_parse_huge_int_returns_error_not_crash():
    """The HTTP face body parser must return an error string, not raise."""
    from revl.mcp.http_face import _decode_args

    huge = b'{"args":[{"n":' + b"1" * 5000 + b"}]}"
    result, err = _decode_args(huge, ["n"])
    assert err is not None
    assert "not JSON" in err


def test_http_face_body_parse_deep_nesting_returns_error_not_crash():
    from revl.mcp.http_face import _decode_args

    deep = b"[" * 10000 + b"]" * 10000
    result, err = _decode_args(deep, [])
    assert err is not None
    assert "not JSON" in err


def test_http_face_body_parse_malformed_still_returns_error():
    from revl.mcp.http_face import _decode_args

    result, err = _decode_args(b"{oops", [])
    assert err is not None
    assert "not JSON" in err


def test_http_face_body_parse_valid_still_parses():
    from revl.mcp.http_face import _decode_args

    result, err = _decode_args(b'{"args":[1,2,3]}', ["a", "b", "c"])
    assert err is None
    assert result == [1, 2, 3]

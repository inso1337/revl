"""Mcp-Param-* header mirror check compares integers exactly (issue #4475, P5-01).

WHAT WAS WRONG. `_param_headers_refusal` compared a mirrored integer header
against the body value via `float(decoded) != float(value)`. Doubles cannot
distinguish integers at or above 2**53, so a header of `"9007199254740993"`
passed the mirror check for a body value of `9007199254740992` — the header
and the body disagreed and the check said nothing. A body value large enough
to overflow a double (10**400) made `float(value)` raise `OverflowError`,
which was not caught (only `ValueError` was), turning a client error into an
unhandled 500.

WHAT IT DOES NOW. The comparison is `int(decoded) != value` — exact integer
arithmetic, no floating point anywhere. `ValueError` (the header is not an
integer literal) and `OverflowError` (defense in depth) both produce the same
refusal as any other mismatch.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.mcp.http_transport import _param_headers_refusal  # noqa: E402


def _tool(*params):
    """A tool schema whose inputSchema declares x-mcp-header annotations."""
    properties = {}
    for name in params:
        properties[name] = {"type": "integer", "x-mcp-header": name}
    return {"inputSchema": {"type": "object", "properties": properties}}


def _headers(**kwargs):
    return {f"Mcp-Param-{k}": v for k, v in kwargs.items()}


def test_large_int_header_mismatch_is_refused():
    """2**53 and 2**53+1 are the same double; the header must still mismatch."""
    tool = _tool("count")
    args = {"count": 9007199254740992}  # 2**53
    headers = _headers(count="9007199254740993")  # 2**53 + 1
    refusal = _param_headers_refusal(tool, args, headers)
    assert refusal is not None
    assert "does not match" in refusal


def test_large_int_header_match_is_accepted():
    tool = _tool("count")
    args = {"count": 9007199254740992}
    headers = _headers(count="9007199254740992")
    assert _param_headers_refusal(tool, args, headers) is None


def test_huge_int_body_does_not_overflow():
    """10**400 overflows a double; the check must refuse or accept, not crash."""
    tool = _tool("big")
    args = {"big": 10 ** 400}
    headers = _headers(big=str(10 ** 400))
    assert _param_headers_refusal(tool, args, headers) is None


def test_huge_int_body_mismatch_is_refused():
    tool = _tool("big")
    args = {"big": 10 ** 400}
    headers = _headers(big=str(10 ** 400 + 1))
    refusal = _param_headers_refusal(tool, args, headers)
    assert refusal is not None
    assert "does not match" in refusal


def test_normal_int_match_is_accepted():
    tool = _tool("n")
    assert _param_headers_refusal(tool, {"n": 42}, _headers(n="42")) is None


def test_normal_int_mismatch_is_refused():
    tool = _tool("n")
    refusal = _param_headers_refusal(tool, {"n": 42}, _headers(n="43"))
    assert refusal is not None
    assert "does not match" in refusal


def test_negative_int_match_is_accepted():
    tool = _tool("n")
    assert _param_headers_refusal(tool, {"n": -7}, _headers(n="-7")) is None


def test_negative_int_mismatch_is_refused():
    tool = _tool("n")
    refusal = _param_headers_refusal(tool, {"n": -7}, _headers(n="7"))
    assert refusal is not None


def test_non_integer_header_is_refused():
    tool = _tool("n")
    refusal = _param_headers_refusal(tool, {"n": 42}, _headers(n="4.2"))
    assert refusal is not None
    assert "does not match" in refusal


def test_float_shaped_header_is_refused():
    """A header of '42.0' must not match a body of 42 — exact comparison."""
    tool = _tool("n")
    refusal = _param_headers_refusal(tool, {"n": 42}, _headers(n="42.0"))
    assert refusal is not None
    assert "does not match" in refusal


def test_scientific_notation_header_is_refused():
    tool = _tool("n")
    refusal = _param_headers_refusal(tool, {"n": 42}, _headers(n="4.2e1"))
    assert refusal is not None


def test_zero_match_is_accepted():
    tool = _tool("n")
    assert _param_headers_refusal(tool, {"n": 0}, _headers(n="0")) is None


def test_zero_mismatch_is_refused():
    tool = _tool("n")
    refusal = _param_headers_refusal(tool, {"n": 0}, _headers(n="1"))
    assert refusal is not None


def test_bool_is_not_treated_as_int():
    """bool is a subclass of int; the int arm must not capture it."""
    tool = {"inputSchema": {"type": "object", "properties": {
        "flag": {"type": "boolean", "x-mcp-header": "flag"},
    }}}
    assert _param_headers_refusal(tool, {"flag": True}, _headers(flag="true")) is None
    refusal = _param_headers_refusal(tool, {"flag": True}, _headers(flag="false"))
    assert refusal is not None


def test_string_param_still_uses_string_comparison():
    tool = {"inputSchema": {"type": "object", "properties": {
        "name": {"type": "string", "x-mcp-header": "name"},
    }}}
    assert _param_headers_refusal(tool, {"name": "alice"}, _headers(name="alice")) is None
    refusal = _param_headers_refusal(tool, {"name": "alice"}, _headers(name="bob"))
    assert refusal is not None


def test_missing_header_is_refused():
    tool = _tool("n")
    refusal = _param_headers_refusal(tool, {"n": 42}, {})
    assert refusal is not None
    assert "missing" in refusal


def test_no_tool_means_no_refusal():
    assert _param_headers_refusal(None, {"n": 42}, {}) is None


def test_no_headers_means_no_refusal_when_no_params_declared():
    tool = {"inputSchema": {"type": "object", "properties": {}}}
    assert _param_headers_refusal(tool, {"n": 42}, {}) is None

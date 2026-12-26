"""MCP stdio serve survives JSON parse errors beyond JSONDecodeError (issue #4489, P6-2).

WHAT WAS WRONG. `revl.mcp.server.serve` caught only `json.JSONDecodeError`
around `json.loads(line)`. But `json.loads` raises other exceptions on
adversarial input: a `ValueError` when an integer literal exceeds Python's
digit limit (Python 3.11+), and a `RecursionError` for deeply nested arrays or
objects. Either escaped the `except` and killed the `revl mcp serve` process
from one input line.

WHAT IT DOES NOW. The `except` catches `(ValueError, RecursionError)`.
`JSONDecodeError` is a subclass of `ValueError`, so malformed JSON still
produces the same `-32700 parse error` response; huge-int and deep-nesting
inputs produce the same response instead of crashing the process.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.mcp import server  # noqa: E402


def _run_serve(lines: list[str]) -> tuple[int, list[dict]]:
    """Feed `lines` to `serve` and return `(exit_code, responses)`."""
    stdin = io.StringIO("\n".join(lines) + "\n")
    stdout = io.StringIO()
    code = server.serve(stdin=stdin, stdout=stdout)
    responses = []
    for line in stdout.getvalue().splitlines():
        if line.strip():
            responses.append(json.loads(line))
    return code, responses


def test_malformed_json_still_returns_parse_error():
    code, responses = _run_serve(["not json at all"])
    assert code == 0
    assert len(responses) == 1
    assert responses[0]["error"]["code"] == -32700
    assert "parse error" in responses[0]["error"]["message"]


def test_huge_integer_literal_returns_parse_error_not_crash():
    """Python 3.11+ raises ValueError (not JSONDecodeError) for int literals
    exceeding the digit limit. This must not kill the serve loop."""
    huge_int = "1" * 5000
    line = '{"jsonrpc": "2.0", "id": 1, "method": "x", "params": {' + f'"n": {huge_int}' + "}}"
    code, responses = _run_serve([line])
    assert code == 0
    assert len(responses) == 1
    assert responses[0]["error"]["code"] == -32700


def test_deep_nesting_returns_parse_error_not_crash():
    """Deeply nested JSON raises RecursionError, not JSONDecodeError."""
    depth = 10000
    line = "[" * depth + "]" * depth
    code, responses = _run_serve([line])
    assert code == 0
    assert len(responses) == 1
    assert responses[0]["error"]["code"] == -32700


def test_serve_continues_after_parse_error():
    """A parse error on one line must not prevent the next line being handled."""
    huge_int = "1" * 5000
    bad_line = f'{{"jsonrpc": "2.0", "id": 1, "params": {{"n": {huge_int}}}}}'
    good_line = '{"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}}'
    code, responses = _run_serve([bad_line, good_line])
    assert code == 0
    assert len(responses) >= 1
    assert responses[0]["error"]["code"] == -32700


def test_empty_lines_are_skipped():
    code, responses = _run_serve(["", "   ", "not json"])
    assert code == 0
    assert len(responses) == 1
    assert responses[0]["error"]["code"] == -32700


def test_valid_json_still_passes_through():
    """A well-formed JSON-RPC message should not produce a parse error."""
    line = '{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}'
    code, responses = _run_serve([line])
    assert code == 0
    for r in responses:
        if "error" in r:
            assert r["error"]["code"] != -32700, "valid JSON should not parse-error"

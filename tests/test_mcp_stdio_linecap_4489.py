"""MCP stdio serve caps line length at MAX_STDIO_LINE (issue #4489, P6-3).

WHAT WAS WRONG. `revl.mcp.server.serve` read requests with `for line in
stdin:`, which calls `readline()` with no size argument — one input line could
allocate without bound. The HTTP transport caps its body at 4 MiB
(`MAX_BODY`); the stdio transport had no equivalent.

WHAT IT DOES NOW. `serve` reads with `stdin.readline(MAX_STDIO_LINE + 1)`.
A line longer than `MAX_STDIO_LINE` (4 MiB, matching the HTTP transport's
`MAX_BODY`) is drained to the next line boundary and refused with a
`-32700 parse error`, then the loop continues with the next line.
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

#: The cap the fix introduces. Hardcoded so the test also runs on the base
#: (where the constant does not exist yet) and fails on behavior, not on a
#: missing attribute.
CAP = 4 * 1024 * 1024


def _run_serve(text: str) -> tuple[int, list[dict]]:
    stdin = io.StringIO(text)
    stdout = io.StringIO()
    code = server.serve(stdin=stdin, stdout=stdout)
    responses = []
    for line in stdout.getvalue().splitlines():
        if line.strip():
            responses.append(json.loads(line))
    return code, responses


def test_normal_line_still_works():
    line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    code, responses = _run_serve(line + "\n")
    assert code == 0
    for r in responses:
        if "error" in r:
            assert r["error"]["code"] != -32700


def test_oversized_line_is_refused_and_loop_continues():
    """A line longer than MAX_STDIO_LINE gets a parse error; the next line
    is still processed."""
    huge = "x" * (CAP + 1)
    good = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    code, responses = _run_serve(huge + "\n" + good + "\n")
    assert code == 0
    errors = [r["error"] for r in responses if "error" in r]
    assert errors, "expected at least one error response"
    assert errors[0]["code"] == -32700
    assert "line too long" in errors[0]["message"]


def test_line_at_exact_cap_is_accepted():
    """A line of exactly MAX_STDIO_LINE characters is not refused."""
    # Build a JSON line that is exactly MAX_STDIO_LINE characters.
    prefix = '{"jsonrpc":"2.0","id":1,"method":"x","params":{"data":"'
    suffix = '"}}'
    filler_len = CAP - len(prefix) - len(suffix)
    line = prefix + "a" * filler_len + suffix
    assert len(line) == CAP
    code, responses = _run_serve(line + "\n")
    assert code == 0
    for r in responses:
        if "error" in r:
            assert "line too long" not in r["error"]["message"]


def test_oversized_line_without_trailing_newline_at_eof():
    """An oversized last line with no trailing newline is still refused."""
    huge = "x" * (CAP + 1)
    code, responses = _run_serve(huge)  # no trailing newline
    assert code == 0
    errors = [r["error"] for r in responses if "error" in r]
    assert errors
    assert errors[0]["code"] == -32700
    assert "line too long" in errors[0]["message"]


def test_empty_lines_still_skipped():
    code, responses = _run_serve("\n\n  \n" + json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
    assert code == 0
    for r in responses:
        if "error" in r:
            assert r["error"]["code"] != -32700


def test_eof_without_newline_still_works():
    line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    code, responses = _run_serve(line)  # no trailing newline
    assert code == 0

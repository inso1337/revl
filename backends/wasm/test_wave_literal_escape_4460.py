"""Issue #4460: `run_component_str` escapes the argument for the WAVE literal.

Before the fix the argument was interpolated raw into the invoke expression
(`--invoke 'func("...")'`), so a `"` closed the literal early and a `\\`
opened an escape — an argument containing either could break out and inject
WAVE expressions. Safe by convention only until now: the quarantine battery
keeps its probes quote/backslash-free. The fix escapes `\\` and `"` before
interpolation, and reads the size refusal on the escaped form (that is what
rides the argv entry).

These tests drive `run_component_str` with `run_component` replaced by a
capture, so they need no wasmtime: they assert the exact invoke expression
for a battery of arguments, that the escaped literal round-trips back to the
original argument, and that the size refusal reads the escaped form.
"""

import pathlib
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parent
ROOT = BACKEND.parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(BACKEND))

import canonical  # noqa: E402

EmitError = canonical.EmitError


def _captured_invoke(monkeypatch, arg: str, func: str = "echo") -> str:
    """Run run_component_str with run_component replaced by a capture."""
    seen = {}

    def fake_run(component_path, invoke, **kwargs):
        seen["invoke"] = invoke
        return '"ok"'

    monkeypatch.setattr(canonical, "run_component", fake_run)
    out = canonical.run_component_str(pathlib.Path("component.wasm"), func, arg)
    assert out == "ok"  # the quoted result is unquoted, as before
    return seen["invoke"]


def _unescape_literal(literal: str) -> str:
    """Read a WAVE string literal body back: `\\\\` -> `\\`, `\\"` -> `"`."""
    out = []
    i = 0
    while i < len(literal):
        if literal[i] == "\\" and i + 1 < len(literal):
            out.append(literal[i + 1])
            i += 2
        else:
            out.append(literal[i])
            i += 1
    return "".join(out)


def test_plain_argument_keeps_a_byte_identical_expression(monkeypatch):
    """Anchor: an argument with neither quote nor backslash — every existing
    caller — sees exactly the expression it saw before the fix."""
    assert _captured_invoke(monkeypatch, "hello") == 'echo("hello")'
    assert _captured_invoke(monkeypatch, "") == 'echo("")'
    assert _captured_invoke(monkeypatch, "x" * 64) == f'echo("{"x" * 64}")'


def test_quote_is_escaped(monkeypatch):
    assert _captured_invoke(monkeypatch, 'a"b') == 'echo("a\\"b")'


def test_backslash_is_escaped(monkeypatch):
    assert _captured_invoke(monkeypatch, "a\\b") == 'echo("a\\\\b")'


def test_injection_attempt_stays_inside_the_literal(monkeypatch):
    """The issue's exploit shape: the argument tries to close the literal and
    inject a second call. Every quote it carries must arrive escaped, so the
    only structural quotes left are the literal's own."""
    arg = '"); inject("x'
    invoke = _captured_invoke(monkeypatch, arg)
    assert invoke == 'echo("\\"); inject(\\"x")'
    # the literal body, read back, is exactly the argument that was passed
    body = invoke[len('echo("'):-len('")')]
    assert _unescape_literal(body) == arg


def test_escaped_literal_round_trips_the_argument(monkeypatch):
    """Battery: whatever the argument holds, the literal body unescapes back
    to it byte for byte."""
    battery = [
        "",
        "plain",
        'a"b',
        "a\\b",
        'a\\"b',
        '""\\\\',
        '"); inject("x',
        "tab\tand\nnewline",
        "unicode: héllo→world",
    ]
    for arg in battery:
        invoke = _captured_invoke(monkeypatch, arg)
        prefix, suffix = 'echo("', '")'
        assert invoke.startswith(prefix) and invoke.endswith(suffix)
        body = invoke[len(prefix):-len(suffix)]
        assert _unescape_literal(body) == arg, f"round trip failed for {arg!r}"


def test_size_refusal_reads_the_escaped_form(monkeypatch):
    """The refusal guards the argv entry, and the escaped form is what rides
    it: an argument of raw quotes at the raw limit doubles once escaped and
    must be refused with the clean EmitError, not an OS Errno 7."""
    limit = canonical.ARGV_STR_LIMIT
    with pytest.raises(EmitError):
        _captured_invoke(monkeypatch, '"' * limit)
    # anchors: plain payloads keep the old threshold exactly
    with pytest.raises(EmitError):
        _captured_invoke(monkeypatch, "a" * (limit + 1))
    assert _captured_invoke(monkeypatch, "a" * limit) == f'echo("{"a" * limit}")'

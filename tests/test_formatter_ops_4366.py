"""PERF-16: formatter reuses _OPERATORS_BY_FIRST instead of double-probing (issue #4366).

The formatter's operator scan did `any(source.startswith(op, i) for op in
_OPERATORS)` followed by `for op in _OPERATORS: if source.startswith(op, i)`,
which means up to 56 startswith probes per source position (28 operators
probed twice). The fix reuses the lexer's `_OPERATORS_BY_FIRST` bucketing, probing
only operators that start with the current character (typically 1-3) in a
single pass, matching the lexer's own approach.

These tests verify:
1. Correctness: operators are still scanned correctly.
2. Performance: far fewer startswith probes per operator position.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.formatter import _scan  # noqa: E402
import revl.formatter as fmt  # noqa: E402


class TrackingStr(str):
    """A str subclass that counts startswith calls."""

    def __new__(cls, value):
        obj = super().__new__(cls, value)
        obj.startswith_count = 0
        return obj

    def startswith(self, *args, **kwargs):
        self.startswith_count += 1
        return super().startswith(*args, **kwargs)


def test_correctness_operators_scanned():
    """All operator types are still scanned correctly."""
    source = 'fn f(a: Int, b: Int) -> Int { return a + b * 2 - 1 }'
    pieces = _scan(source, "test.rvl")
    ops = [p.text for p in pieces if p.kind == fmt._OP]
    assert "+" in ops
    assert "*" in ops
    assert "-" in ops
    assert "->" in ops


def test_correctness_multi_char_operators():
    """Multi-char operators are matched correctly."""
    source = "fn f() -> Bool { return a == b && c != d || e <= f }"
    pieces = _scan(source, "test.rvl")
    ops = [p.text for p in pieces if p.kind == fmt._OP]
    assert "==" in ops
    assert "&&" in ops
    assert "!=" in ops
    assert "||" in ops
    assert "<=" in ops


def test_correctness_arrow_operator():
    """The -> arrow is scanned as an operator."""
    source = "fn f(x: Int) -> Int { return x }"
    pieces = _scan(source, "test.rvl")
    ops = [p.text for p in pieces if p.kind == fmt._OP]
    assert "->" in ops


def test_fewer_startswith_probes():
    """The fixed scan makes significantly fewer startswith probes.

    On the base code, each operator position does `any(...)` over all ~28
    operators, then a `for` loop over all ~28 again; up to 56 probes.
    With `_OPERATORS_BY_FIRST`, only operators sharing the current character's
    first byte are probed (typically 1-3), in a single pass.
    """
    # A source with many operator positions
    source = TrackingStr(
        "fn f(a: Int, b: Int, c: Int) -> Int { "
        "return a + b - c * 2 / 3 % 4 == 5 && True || False }"
    )
    _scan(source, "test.rvl")

    # Count operator characters in the source
    op_chars = set("+-*/%<>=!&|^~")
    op_positions = sum(1 for ch in source if ch in op_chars)

    # On base: up to 56 probes per operator position (28 ops x 2 passes)
    # With fix: typically 1-3 probes per operator position
    # We assert a generous bound: average probes per operator position < 10
    # (base would be ~20-56 depending on match position)
    if op_positions > 0:
        avg_probes = source.startswith_count / op_positions
        assert avg_probes < 10, (
            f"expected <10 avg startswith probes per operator position, "
            f"got {avg_probes:.1f} ({source.startswith_count} total for "
            f"{op_positions} operator chars); the double-probe over all "
            f"operators is still present"
        )


def test_source_inspection_uses_by_first():
    """Verify the fix uses _OPERATORS_BY_FIRST."""
    import inspect
    src = inspect.getsource(fmt._scan_one)
    assert "_OPERATORS_BY_FIRST" in src, (
        "expected `_OPERATORS_BY_FIRST` in _scan_one source"
    )
    # The old double-probe pattern should be gone from the function body
    body_lines = []
    in_docstring = False
    for line in src.split("\n"):
        if '"""' in line:
            in_docstring = not in_docstring
            continue
        if not in_docstring:
            body_lines.append(line)
    body = "\n".join(body_lines)
    assert "any(source.startswith(op, i) for op in _OPERATORS)" not in body, (
        "the old `any(... for op in _OPERATORS)` double-probe should be gone"
    )
"""Issue #4365 (PERF-15): every string, template and number literal in the
formatter's trivia scan computed its line as `source.count("\\n", 0, start) +
1` — a scan from position 0 per literal, O(k·n), quadratic on literal-dense
files and paid on every `revl fmt` (twice on the refusal path).

The fix (`src/revl/formatter.py::_LineMap`): the scan walks left to right, so
the line is tracked incrementally — each newline is counted once instead of
once per literal. The line handed to the lexer is the same true line as
before, so error messages and formatted output are byte-identical; only the
counting work changes.

These tests pin (a) the tracker's exact equivalence with the old formula at
every offset, and (b) the linear counting bound that the old per-literal
scan from 0 violates by two orders of magnitude.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import formatter  # noqa: E402


class _CountingSource(str):
    """A source that records the total span every `count` call scans."""

    scanned = 0

    def count(self, sub, start=0, end=None):  # type: ignore[override]
        end = len(self) if end is None else end
        type(self).scanned += max(0, end - start)
        return super().count(sub, start, end)


def test_line_map_matches_the_old_formula_at_every_offset():
    """The incremental tracker returns exactly `count("\\n", 0, offset) + 1`
    at every offset — including across a multi-line triple-quoted string, a
    template and a number — so no error message changes line."""
    source = ('let a = 1\nlet s = """x\ny\nz"""\nlet t = `q ${1}`\n'
              'let n = 42\nlet b = "s"\n')
    lines = formatter._LineMap(source)
    for offset in range(len(source) + 1):
        assert lines.at(offset) == source.count("\n", 0, offset) + 1


def test_line_map_is_stable_on_a_repeated_query():
    source = "let a = 1\nlet b = 2\n"
    lines = formatter._LineMap(source)
    assert lines.at(10) == 2
    assert lines.at(10) == 2          # a repeated query counts nothing new
    assert lines.at(len(source)) == source.count("\n", 0, len(source)) + 1


def test_scan_counts_each_newline_once_not_once_per_literal():
    """The old per-literal `count("\\n", 0, start)` scanned from 0 for every
    literal: on 400 literal lines the total counted span is ~200x the source
    size. The incremental tracker counts each region once, so the total stays
    linear — the bound below separates the two by two orders of magnitude."""
    source = _CountingSource(
        "\n".join(f'let s{i} = "value number {i} with some text"'
                  for i in range(400)) + "\n")
    _CountingSource.scanned = 0
    formatter._scan(source, "bench.rvl")
    assert _CountingSource.scanned <= 2 * len(source)

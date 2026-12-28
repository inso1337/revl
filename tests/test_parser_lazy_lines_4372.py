"""PERF-22: Parser._src_lines is split lazily on first use (issue #4372).

`Parser.__init__` ran `source.split("\\n")` on every construction — including
each interpolation sub-parser — but `_src_lines` is read only by `_doc_above`.
A Parser that never calls `_doc_above` (the common case) paid the split cost
for nothing. The split is now deferred until `_doc_above` first needs it.

These tests verify that constructing a Parser does not split the source, and
that `_doc_above` produces identical results with the lazy split.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.parser import Parser  # noqa: E402


def test_parser_construction_does_not_split_source():
    """Constructing a Parser leaves _src_lines as None (no split yet)."""
    source = "fn f() -> Int = 42\n" * 100  # 100 lines
    p = Parser(source, "test.rvl")
    assert p._src_lines is None, "source should not be split at construction"


def test_doc_above_triggers_lazy_split():
    """Calling _doc_above splits the source on first use."""
    source = "// doc comment\nfn f() -> Int = 42\n"
    p = Parser(source, "test.rvl")
    assert p._src_lines is None

    # Parse to populate tokens, then call _doc_above
    program = p.parse()
    # Find the fn's line and call _doc_above
    result = p._doc_above(2)  # line 2 is the fn declaration
    assert p._src_lines is not None, "split should happen on first _doc_above"
    assert result == "doc comment"


def test_doc_above_result_unchanged():
    """The lazy split produces the same _doc_above results as the eager split."""
    source = (
        "// line one\n"
        "// line two\n"
        "fn f() -> Int = 42\n"
        "\n"
        "// another doc\n"
        "fn g() -> Int = 0\n"
    )
    p = Parser(source, "test.rvl")
    p.parse()

    # _doc_above for line 3 (fn f) should return "line one\nline two"
    result_f = p._doc_above(3)
    assert result_f == "line one\nline two", f"got {result_f!r}"

    # _doc_above for line 6 (fn g) should return "another doc"
    result_g = p._doc_above(6)
    assert result_g == "another doc", f"got {result_g!r}"

    # _doc_above for line 4 (blank) should return None
    result_blank = p._doc_above(4)
    assert result_blank is None


def test_src_lines_cached_after_first_access():
    """After the first _doc_above call, _src_lines is cached (not re-split)."""
    source = "// doc\nfn f() -> Int = 42\n"
    p = Parser(source, "test.rvl")
    p.parse()

    p._doc_above(2)
    first_lines = p._src_lines
    assert first_lines is not None

    p._doc_above(2)
    second_lines = p._src_lines
    assert first_lines is second_lines, "same list object should be cached"


def test_parser_without_doc_above_never_splits():
    """A Parser that only lexes/parses without calling _doc_above never splits."""
    source = "fn f() -> Int = 42\nfn g() -> Int = 0\nfn h() -> Int = 1\n"
    p = Parser(source, "test.rvl")
    program = p.parse()
    assert program is not None
    assert p._src_lines is None, "parse alone should not trigger the split"

"""PERF-21: _tail_end_line uses a precomputed index, not an O(n) slice (issue #4371).

`_tail_end_line` sliced `self.toks[index + 1:]` per suspect template — an
O(n) list copy plus O(n) scan, called once per suspect on the parse-failure
path (O(n·k) worst case). The fix precomputes a next-template-line index in
one reverse pass, cached on the Parser instance, making each call O(1).

These tests verify:
1. Correctness: the same results as the slice-based scan.
2. Performance: no list slicing occurs; the index is precomputed once.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.lexer import Token  # noqa: E402
from revl.parser import Parser  # noqa: E402


def _make_parser(tokens: list[Token]) -> Parser:
    """Construct a Parser with the given tokens, bypassing __init__."""
    p = Parser.__new__(Parser)
    p.toks = tokens
    p.filename = "test.rvl"
    return p


def _tok(kind: str, line: int) -> Token:
    return Token(kind=kind, value=None, line=line)


def test_correctness_next_template_found():
    """Returns the line of the next template token after `index`."""
    tokens = [
        _tok("ident", 1),
        _tok("template", 5),
        _tok("ident", 6),
        _tok("template", 10),
        _tok("eof", 11),
    ]
    p = _make_parser(tokens)
    # index 0: next template is at index 1, line 5
    assert p._tail_end_line(0) == 5
    # index 1: next template is at index 3, line 10
    assert p._tail_end_line(1) == 10
    # index 2: next template is at index 3, line 10
    assert p._tail_end_line(2) == 10


def test_correctness_no_template_after():
    """Returns None when no template token follows."""
    tokens = [
        _tok("ident", 1),
        _tok("template", 5),
        _tok("ident", 6),
        _tok("eof", 7),
    ]
    p = _make_parser(tokens)
    # index 1 (the template): no template after it
    assert p._tail_end_line(1) is None
    # index 2: no template after
    assert p._tail_end_line(2) is None
    # index 0: next template is at index 1, line 5
    assert p._tail_end_line(0) == 5


def test_correctness_empty_tokens():
    """Handles an empty token list."""
    p = _make_parser([])
    assert p._tail_end_line(0) is None


def test_correctness_index_at_end():
    """Handles index at or past the last token."""
    tokens = [
        _tok("ident", 1),
        _tok("template", 5),
    ]
    p = _make_parser(tokens)
    # index 1 (last token): nothing after
    assert p._tail_end_line(1) is None


def test_no_slice_on_call():
    """The precomputed index path does not slice the token list.

    On the base code, `self.toks[index + 1:]` creates a new list on every
    call. With the fix, the index is precomputed once and each call is an
    O(1) list lookup. We verify by using a list subclass that tracks slice
    access.
    """

    class SliceTrackingList(list):
        def __init__(self, *args):
            super().__init__(*args)
            self.slice_count = 0

        def __getitem__(self, key):
            if isinstance(key, slice):
                self.slice_count += 1
            return super().__getitem__(key)

    tokens = SliceTrackingList([
        _tok("ident", 1),
        _tok("template", 5),
        _tok("ident", 6),
        _tok("template", 10),
        _tok("eof", 11),
    ])
    p = _make_parser(tokens)
    p.toks = tokens

    result1 = p._tail_end_line(0)
    result2 = p._tail_end_line(1)
    result3 = p._tail_end_line(2)

    assert result1 == 5
    assert result2 == 10
    assert result3 == 10
    assert tokens.slice_count == 0, (
        f"expected 0 slice operations on the token list, got {tokens.slice_count} — "
        f"the O(n) slice is still present"
    )


def test_index_precomputed_once():
    """The next-template-line index is computed once and cached."""
    tokens = [
        _tok("ident", 1),
        _tok("template", 5),
        _tok("ident", 6),
        _tok("template", 10),
        _tok("eof", 11),
    ]
    p = _make_parser(tokens)

    # Before any call, the cache should not exist
    assert not hasattr(p, "_next_template_lines")

    # First call populates the cache
    p._tail_end_line(0)
    assert hasattr(p, "_next_template_lines")
    cached = p._next_template_lines

    # Second call uses the same cached list (no recomputation)
    p._tail_end_line(1)
    assert p._next_template_lines is cached


def test_source_inspection_has_precompute():
    """Verify the precomputed index is present in the source."""
    import inspect
    src = inspect.getsource(Parser._tail_end_line)
    assert "_next_template_lines" in src, (
        "expected `_next_template_lines` cache in _tail_end_line source"
    )
    # Check the function body (after the docstring) for the old slice pattern
    lines = src.split("\n")
    # Find the end of the docstring (closing """)
    in_docstring = False
    body_lines = []
    for line in lines:
        if '"""' in line:
            in_docstring = not in_docstring
            continue
        if not in_docstring:
            body_lines.append(line)
    body = "\n".join(body_lines)
    assert "self.toks[index + 1:]" not in body, (
        "the O(n) slice `self.toks[index + 1:]` should be gone from the function body"
    )
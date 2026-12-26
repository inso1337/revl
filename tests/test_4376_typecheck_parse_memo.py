"""Issue #4376 (PERF-27): one `compatible()` call scanned each type spelling
at least four times via `parse_type`/`structural_fields` — types are plain
strings re-parsed at every expression boundary of every body. Measured on one
compile of selfhost/lower.rvl: 698,206 `parse_type` calls over 592 distinct
spellings, 53,742 `structural_fields` calls over 399 distinct.

The fix (`src/revl/typecheck.py`): both parsers are pure functions of the
spelling string, so their computation is memoized (`_parse_type_memo`,
`_structural_fields_memo`, bounded `lru_cache`s) and the public wrappers hand
out a fresh list/dict per call, so no caller can mutate the memo and the
returned containers behave exactly as before. `nominal_record_fields` (516
calls per compile — negligible) is deliberately left unmemoized: its key
would have to include the mutable types table.

These tests pin the memo engaging (repeated spellings parse once), the
copy-on-return mutation safety, and the bounded cache.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import typecheck  # noqa: E402


def test_repeated_spellings_parse_once(monkeypatch):
    """50 reads of one spelling perform the underlying split once, where the
    unmemoized parser split once per call."""
    calls: list[str] = []
    real = typecheck._split_top_level

    def counting(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(typecheck, "_split_top_level", counting)
    spelling = "List[Row4376memo]"      # unique: no cross-test cache pollution
    for _ in range(50):
        assert typecheck.parse_type(spelling) == ("List", ["Row4376memo"])
    assert len(calls) == 1


def test_structural_fields_repeated_spelling_parses_once(monkeypatch):
    calls: list[str] = []
    real = typecheck._split_top_level

    def counting(text):
        calls.append(text)
        return real(text)

    monkeypatch.setattr(typecheck, "_split_top_level", counting)
    spelling = "{a4376: Int, b4376: Str}"
    for _ in range(50):
        assert typecheck.structural_fields(spelling) == {"a4376": "Int", "b4376": "Str"}
    assert len(calls) == 1


def test_returned_containers_are_fresh_per_call():
    """Copy-on-return: mutating a returned list or dict cannot poison the
    memo — the next call sees the same value as the first."""
    head, args = typecheck.parse_type("List[Row4376fresh]")
    args.append("MUTATED")
    assert typecheck.parse_type("List[Row4376fresh]") == ("List", ["Row4376fresh"])

    fields = typecheck.structural_fields("{a4376fresh: Int}")
    assert fields is not None
    fields["injected"] = "Str"
    assert typecheck.structural_fields("{a4376fresh: Int}") == {"a4376fresh": "Int"}


def test_parse_type_values_unchanged_across_spellings():
    """The memo returns exactly what the direct parse returned."""
    cases = {
        None: (None, []),
        "": (None, []),
        "Str": ("Str", []),
        "List[Row]": ("List", ["Row"]),
        "Map[Str, List[Int]]": ("Map", ["Str", "List[Int]"]),
        "(Int, Str) -> Bool": (typecheck.FN_HEAD, ["Int", "Str", "Bool"]),
        "Opt[Outer[Inner]]": ("Opt", ["Outer[Inner]"]),
        # the bracket branch does not strip: trailing spaces keep the raw
        # spelling as the head with no args (base behavior, preserved)
        "  List[Spaced]  ": ("  List[Spaced]  ", []),
    }
    for spelling, expected in cases.items():
        assert typecheck.parse_type(spelling) == expected, spelling


def test_structural_fields_values_unchanged_across_spellings():
    assert typecheck.structural_fields(None) is None
    assert typecheck.structural_fields("Int") is None
    assert typecheck.structural_fields("{}") == {}
    assert typecheck.structural_fields("{a: Int, h: Str}") == {"a": "Int", "h": "Str"}
    assert typecheck.structural_fields("{a: Int, a: Str}") == {"a": "Str"}  # last wins
    assert typecheck.structural_fields("{a}") == {}          # no colon: skipped
    assert typecheck.structural_fields("  {a: Int}  ") == {"a": "Int"}


def test_memo_is_bounded():
    """A long-running process (the LSP) seeing unbounded spellings cannot
    grow the memo without limit."""
    for i in range(9000):
        typecheck.parse_type(f"List[Bound4376_{i}]")
    assert typecheck._parse_type_memo.cache_info().currsize <= 8192

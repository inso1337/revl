"""Issue #4209: a deep unit's cache entry is encoded, serialised and parsed
back inside `recursion_headroom`, so the default recursion limit no longer
costs the reuse.

`UnitCache.parse` runs after `Parser.parse` has given itself `recursion_headroom`
and left it, so the entry's encode, serialise and parse-back ran at whatever
limit the embedder had. A program whose tree is deep enough that encoding it
exceeds that limit was compiled correctly but never cached: the write was
dropped (a `RecursionError` the writer swallows by design) and every compile
rebuilt the unit. On Python 3.11, where `json.dumps` and `json.loads` count
against the limit too, the issue's 400-term chain already missed at the
default limit; on 3.12 the same mechanism shows from ~800 terms, and these
tests use 1200 so the base is red at the default limit on any version.

The read side keeps its fail-closed contract: an entry nested deeper than
even the headroom is still a plain miss, never an escaped `RecursionError`.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402

TERMS = 1200


def _chain(terms: int) -> str:
    """The issue's shape: one function whose body is a long expression chain."""
    return "fn f() -> Int {\n  return " + " + ".join(["1"] * terms) + "\n}\n"


def _compile(src: Path, cache: Path) -> tuple[dict, dict]:
    report: dict = {}
    document = compile_files([str(src)], cache_dir=str(cache), report=report)
    return document, report["unit_cache"]


def test_a_deep_unit_is_written_and_reused(tmp_path):
    """The issue's repro at the default recursion limit: the first compile
    writes the entry and the second reads it back, where the base dropped the
    write (the encoder walks the tree outside `recursion_headroom`, exceeds
    the default limit, and the swallowed `RecursionError` left no entry)."""
    src = tmp_path / "deep.rvl"
    src.write_text(_chain(TERMS), encoding="utf-8")
    cache = tmp_path / "units"
    cold = compile_files([str(src)])

    first, built = _compile(src, cache)
    assert first == cold
    assert built["built"] == [str(src)]
    assert built["reused"] == []
    # the entry was actually written, not silently dropped
    entries = [p for p in cache.iterdir() if p.suffix != ".tmp"] if cache.is_dir() else []
    assert entries, "no entry was written: the write was dropped at this depth"

    second, read = _compile(src, cache)
    assert second == cold
    assert read["built"] == [], "the deep unit was rebuilt instead of reused"
    assert read["reused"] == [str(src)]


def test_an_entry_deeper_than_the_headroom_is_still_a_plain_miss(tmp_path):
    """Fail-closed read path: an entry nested deeper than even the headroom
    is a miss — the compile rebuilds the unit and returns the cold document,
    and no `RecursionError` escapes."""
    src = tmp_path / "plain.rvl"
    src.write_text("fn f() -> Int {\n  return 1\n}\n", encoding="utf-8")
    cache = tmp_path / "units"
    cold = compile_files([str(src)])

    first, _ = _compile(src, cache)
    assert first == cold
    entries = [p for p in cache.iterdir() if p.suffix != ".tmp"]
    assert len(entries) == 1

    # nested past the headroom (12000 frames), far past the default limit
    entries[0].write_text("[" * 20000 + "]" * 20000, encoding="utf-8")

    second, read = _compile(src, cache)
    assert second == cold
    assert read["reused"] == []
    assert read["built"] == [str(src)]
    # the rebuild wrote a whole, valid entry again
    assert json.loads(entries[0].read_text(encoding="utf-8"))["key"]

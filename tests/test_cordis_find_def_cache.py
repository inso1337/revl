"""PERF-63: _find_def results are memoized per (name, module) (issue #4412).

The cordis importer's `_Records._find_def` scanned the full module text with up
to three regex searches per nominal type reference, even when the same
`(name, module)` pair had been resolved before. Top-level calls are now
memoized; recursive calls (non-empty `seen`) bypass the cache because their
result depends on cycle-detection state.

These tests count `re.search` calls within the `import_cordis` module across
repeated `_find_def` invocations for the same `(name, ctx)`: without the cache
every call re-scans; with it only the first does.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import import_cordis  # noqa: E402
from revl.import_cordis import _Records  # noqa: E402

_SOURCE = """
export interface CacheEntry {
  key: string;
  value: string;
}

export interface Store {
  get(key: string): CacheEntry | undefined;
  set(key: string, value: string): void;
}

export type Branded<T> = string & { readonly __brand: T };
"""


def _count_searches(monkeypatch):
    """Monkeypatch re.search in the import_cordis module to count calls."""
    call_count = 0
    real_search = re.search

    def counting_search(pattern, string, *args, **kwargs):
        nonlocal call_count
        call_count += 1
        return real_search(pattern, string, *args, **kwargs)

    monkeypatch.setattr(import_cordis.re, "search", counting_search)
    return lambda: call_count


def test_find_def_cached_per_name_and_module(monkeypatch):
    """Repeated _find_def calls for the same (name, ctx) scan at most once."""
    get_count = _count_searches(monkeypatch)
    records = _Records(_SOURCE, "plugin.ts")

    r1 = records._find_def("CacheEntry", "plugin.ts")
    count_after_first = get_count()
    r2 = records._find_def("CacheEntry", "plugin.ts")
    r3 = records._find_def("CacheEntry", "plugin.ts")
    count_after_all = get_count()

    assert r1 is not None and "fields" in r1
    assert r1 == r2 == r3
    assert count_after_first > 0, "first call should scan the module text"
    assert count_after_all == count_after_first, (
        f"re.search called {count_after_all} times total, {count_after_first} "
        f"after the first call; caching should prevent additional scans")


def test_find_def_cache_keyed_on_name_and_module(monkeypatch):
    """Different names have independent cache entries: each name's first
    lookup scans, subsequent lookups are cached."""
    get_count = _count_searches(monkeypatch)
    records = _Records(_SOURCE, "plugin.ts")

    records._find_def("CacheEntry", "plugin.ts")
    count_a1 = get_count()
    records._find_def("CacheEntry", "plugin.ts")
    count_a2 = get_count()
    records._find_def("Store", "plugin.ts")
    count_b1 = get_count()
    records._find_def("Store", "plugin.ts")
    count_b2 = get_count()

    assert count_a2 == count_a1, "second CacheEntry lookup should be cached"
    assert count_b1 > count_a2, "first Store lookup should scan"
    assert count_b2 == count_b1, "second Store lookup should be cached"


def test_find_def_cache_negative_result(monkeypatch):
    """A name with no definition is also cached: the negative lookup does not
    re-scan on every call."""
    get_count = _count_searches(monkeypatch)
    records = _Records(_SOURCE, "plugin.ts")

    r1 = records._find_def("NonExistent", "plugin.ts")
    count_after_first = get_count()
    r2 = records._find_def("NonExistent", "plugin.ts")
    r3 = records._find_def("NonExistent", "plugin.ts")
    count_after_all = get_count()

    assert r1 is None and r2 is None and r3 is None
    assert count_after_first > 0, "first negative lookup should scan"
    assert count_after_all == count_after_first, (
        f"re.search called {count_after_all} times total, {count_after_first} "
        f"after the first call; negative results should also be cached")

"""PERF-34: _sources() is memoized per root directory (issue #4383).

`_sources(root)` parsed every .py file under the package with `ast.parse` on
every call. `emitted_codes()` and the propagated-codes scan each called it
independently, so the ~2s parse of the whole package ran multiple times per
process (paid at test import time). The result is now memoized per root
directory.

These tests count `ast.parse` calls across repeated `_sources()` invocations
for the same root: without the cache every call re-parses; with it only the
first does.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import emitted_codes  # noqa: E402


def _reset_cache(monkeypatch):
    """Reset the module-level cache so each test starts fresh.
    No-op on base where the cache does not exist."""
    if hasattr(emitted_codes, "_sources_cache"):
        monkeypatch.setattr(emitted_codes, "_sources_cache", {})


def test_sources_memoized_per_root(monkeypatch, tmp_path):
    """Repeated _sources() calls for the same root parse at most once."""
    _reset_cache(monkeypatch)

    # Create a minimal package directory
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "b.py").write_text("y = 2\n", encoding="utf-8")

    parse_count = 0
    real_parse = ast.parse

    def counting_parse(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    monkeypatch.setattr(emitted_codes.ast, "parse", counting_parse)

    r1 = emitted_codes._sources(pkg)
    count_after_first = parse_count
    r2 = emitted_codes._sources(pkg)
    r3 = emitted_codes._sources(pkg)
    count_after_all = parse_count

    assert r1 == r2 == r3
    assert count_after_first == 2, "first call should parse 2 files"
    assert count_after_all == count_after_first, (
        f"ast.parse called {count_after_all} times total, {count_after_first} "
        f"after the first call; memoization should prevent additional parses")


def test_sources_cache_keyed_on_root(monkeypatch, tmp_path):
    """Different root directories have independent cache entries."""
    _reset_cache(monkeypatch)

    pkg_a = tmp_path / "a"
    pkg_a.mkdir()
    (pkg_a / "x.py").write_text("x = 1\n", encoding="utf-8")

    pkg_b = tmp_path / "b"
    pkg_b.mkdir()
    (pkg_b / "y.py").write_text("y = 2\n", encoding="utf-8")

    parse_count = 0
    real_parse = ast.parse

    def counting_parse(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    monkeypatch.setattr(emitted_codes.ast, "parse", counting_parse)

    emitted_codes._sources(pkg_a)
    count_a1 = parse_count
    emitted_codes._sources(pkg_a)
    count_a2 = parse_count
    emitted_codes._sources(pkg_b)
    count_b1 = parse_count
    emitted_codes._sources(pkg_b)
    count_b2 = parse_count

    assert count_a2 == count_a1, "second call for pkg_a should be cached"
    assert count_b1 > count_a2, "first call for pkg_b should parse"
    assert count_b2 == count_b1, "second call for pkg_b should be cached"


def test_emitted_codes_uses_cached_sources(monkeypatch, tmp_path):
    """emitted_codes() benefits from the _sources() cache on repeat calls."""
    _reset_cache(monkeypatch)

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "module.py").write_text(
        'from revl.errors import RevlError\n'
        'def f():\n'
        '    raise RevlError(code="TEST_CODE")\n',
        encoding="utf-8")

    parse_count = 0
    real_parse = ast.parse

    def counting_parse(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    monkeypatch.setattr(emitted_codes.ast, "parse", counting_parse)

    emitted_codes.emitted_codes(pkg)
    count_after_first = parse_count
    emitted_codes.emitted_codes(pkg)
    count_after_second = parse_count

    assert count_after_second == count_after_first, (
        f"second emitted_codes() call should use cached sources: "
        f"{count_after_first} vs {count_after_second}")

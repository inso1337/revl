"""PERF-20: derive() is memoized per process and shares one AST (issue #4370).

`derive()` called `parser_methods(source)` and `parser_constants(source)`,
each of which ran `ast.parse` over the ~537 KB parser module. The source was
parsed twice per `derive()` call, and `derive()` itself was called fresh from
every `render()`/`committed_files()`/`notes_text()` call site. The result is
now memoized per process for the default source, and the AST is parsed once
and shared between `parser_methods` and `parser_constants`.

These tests count `ast.parse` calls across repeated `derive()` invocations:
without the cache every call re-parses; with it only the first does.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import source_grammar  # noqa: E402


def _reset_cache(monkeypatch):
    """Reset the module-level cache so each test starts fresh.
    No-op on base where the cache does not exist."""
    if hasattr(source_grammar, "_derive_cache"):
        monkeypatch.setattr(source_grammar, "_derive_cache", {})


def test_derive_memoized_per_process(monkeypatch):
    """Repeated derive() calls with the default source parse at most once."""
    _reset_cache(monkeypatch)

    parse_count = 0
    real_parse = ast.parse

    def counting_parse(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    monkeypatch.setattr(source_grammar.ast, "parse", counting_parse)

    r1 = source_grammar.derive()
    count_after_first = parse_count
    r2 = source_grammar.derive()
    r3 = source_grammar.derive()
    count_after_all = parse_count

    assert r1 == r2 == r3
    assert count_after_first >= 1, "first call should parse"
    assert count_after_all == count_after_first, (
        f"ast.parse called {count_after_all} times total, {count_after_first} "
        f"after the first call; memoization should prevent additional parses")


def test_derive_shares_ast_between_methods_and_constants(monkeypatch):
    """Within a single derive() call, ast.parse is called once (not twice:
    once for parser_methods and once for parser_constants)."""
    _reset_cache(monkeypatch)

    parse_count = 0
    real_parse = ast.parse

    def counting_parse(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    monkeypatch.setattr(source_grammar.ast, "parse", counting_parse)

    source_grammar.derive()

    # With a shared AST, derive() parses exactly once.
    # Without sharing, it would parse twice (methods + constants).
    assert parse_count == 1, (
        f"ast.parse called {parse_count} times during one derive(); "
        f"shared AST should limit it to 1")


def test_derive_custom_source_not_cached(monkeypatch):
    """A custom source is never cached: each call parses fresh."""
    _reset_cache(monkeypatch)

    parse_count = 0
    real_parse = ast.parse

    def counting_parse(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    monkeypatch.setattr(source_grammar.ast, "parse", counting_parse)

    # Use the real parser source as a "custom" source (passed explicitly)
    custom = source_grammar._parser_module_source()
    source_grammar.derive(custom)
    count_after_first = parse_count
    source_grammar.derive(custom)
    count_after_second = parse_count

    # Custom sources are not cached: each call parses fresh
    assert count_after_second > count_after_first, (
        f"custom source should not be cached: {count_after_first} vs "
        f"{count_after_second}")


def test_derive_cache_returns_identical_result():
    """The cached result is byte-identical to a fresh derivation."""
    if hasattr(source_grammar, "_derive_cache"):
        source_grammar._derive_cache.clear()

    r1 = source_grammar.derive()
    r2 = source_grammar.derive()
    assert r1 == r2
    # Verify the result has the expected structure
    rules, notes, unguarded = r1
    assert isinstance(rules, dict)
    assert isinstance(notes, dict)
    assert isinstance(unguarded, (list, tuple, set, frozenset))

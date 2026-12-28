"""PERF-30: identical-module canonicalization keys by (basename, text) (issue #4379).

`_canonicalize_identical_module_copies` scanned all candidates pairwise for
each module — O(M²) calls to `_same_loaded_module_copy`, each potentially
paying an O(file size) text comparison. The fix groups candidates by
`(basename, source_text)` so each module only compares against others that
could actually be identical copies.

These tests verify:
1. Correctness: byte-identical copies are still detected and canonicalized.
2. Performance: the number of `_same_loaded_module_copy` calls scales
   linearly, not quadratically, with the number of modules.
3. Edge cases: modules with no source text, same-path modules, root modules.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import (  # noqa: E402
    _LoadedModule,
    _ModuleLoader,
    _canonicalize_identical_module_copies,
    _same_loaded_module_copy,
)
from revl.parser import Program  # noqa: E402


def _make_module(path: str) -> _LoadedModule:
    return _LoadedModule(
        path=path,
        dir=os.path.dirname(path),
        program=Program(filename=path),
    )


def _make_loader(
    modules: list[_LoadedModule],
    sources: dict[str, str] | None = None,
    disk_reads: dict[str, str] | None = None,
) -> _ModuleLoader:
    loader = _ModuleLoader.__new__(_ModuleLoader)
    loader._cache = {m.path: m for m in modules}
    loader._sources = {os.path.abspath(k): v for k, v in (sources or {}).items()}
    loader.disk_reads = {os.path.abspath(k): v for k, v in (disk_reads or {}).items()}
    return loader


def test_identical_copies_still_canonicalized():
    """Byte-identical modules with the same basename are still merged."""
    text = "fn foo() -> Int { return 42 }\n"
    mod_a = _make_module("/proj/a/utils.rvl")
    mod_b = _make_module("/proj/b/utils.rvl")  # identical copy
    mod_c = _make_module("/proj/c/other.rvl")  # different basename

    loader = _make_loader(
        [mod_a, mod_b, mod_c],
        sources={
            "/proj/a/utils.rvl": text,
            "/proj/b/utils.rvl": text,
            "/proj/c/other.rvl": "fn bar() -> Int { return 0 }\n",
        },
    )

    _canonicalize_identical_module_copies(loader, [])

    # mod_b should be canonicalized to mod_a (same basename, same text)
    assert loader._cache["/proj/b/utils.rvl"] is mod_a
    # mod_a stays as-is
    assert loader._cache["/proj/a/utils.rvl"] is mod_a
    # mod_c has a different basename — untouched
    assert loader._cache["/proj/c/other.rvl"] is mod_c


def test_different_text_same_basename_not_merged():
    """Same basename but different content must NOT be merged."""
    mod_a = _make_module("/proj/a/utils.rvl")
    mod_b = _make_module("/proj/b/utils.rvl")

    loader = _make_loader(
        [mod_a, mod_b],
        sources={
            "/proj/a/utils.rvl": "fn foo() -> Int { return 1 }\n",
            "/proj/b/utils.rvl": "fn foo() -> Int { return 2 }\n",
        },
    )

    _canonicalize_identical_module_copies(loader, [])

    assert loader._cache["/proj/a/utils.rvl"] is mod_a
    assert loader._cache["/proj/b/utils.rvl"] is mod_b


def test_root_modules_never_canonicalized():
    """Root modules are excluded from canonicalization even if identical."""
    text = "fn foo() -> Int { return 42 }\n"
    root_a = _make_module("/proj/a/main.rvl")
    root_b = _make_module("/proj/b/main.rvl")

    loader = _make_loader(
        [root_a, root_b],
        sources={
            "/proj/a/main.rvl": text,
            "/proj/b/main.rvl": text,
        },
    )

    _canonicalize_identical_module_copies(loader, [root_a, root_b])

    assert loader._cache["/proj/a/main.rvl"] is root_a
    assert loader._cache["/proj/b/main.rvl"] is root_b


def test_modules_without_source_text_skipped():
    """Modules with no source text (not in _sources or disk_reads) are skipped."""
    mod_a = _make_module("/proj/a/utils.rvl")
    mod_b = _make_module("/proj/b/utils.rvl")

    # No sources, no disk_reads — _module_source_text returns None for both
    loader = _make_loader([mod_a, mod_b])

    # Should not raise and should not merge (text is None → can never match)
    _canonicalize_identical_module_copies(loader, [])

    assert loader._cache["/proj/a/utils.rvl"] is mod_a
    assert loader._cache["/proj/b/utils.rvl"] is mod_b


def test_pairwise_calls_scale_linearly(monkeypatch):
    """The number of _same_loaded_module_copy calls is O(M), not O(M²).

    With N modules sharing a basename but all having different content, the
    base code calls _same_loaded_module_copy O(N²) times (each module scans
    all previous candidates). The fix groups by (basename, text), so modules
    with different text never compare against each other — O(N) calls total.
    """
    N = 20
    modules = []
    sources = {}
    for i in range(N):
        path = f"/proj/mod{i}/utils.rvl"
        mod = _make_module(path)
        modules.append(mod)
        sources[path] = f"fn fn_{i}() -> Int {{ return {i} }}\n"

    loader = _make_loader(modules, sources=sources)

    call_count = 0
    real_fn = _same_loaded_module_copy

    def counting_fn(loader_arg, left, right):
        nonlocal call_count
        call_count += 1
        return real_fn(loader_arg, left, right)

    monkeypatch.setattr(
        "revl.compiler._same_loaded_module_copy", counting_fn
    )

    _canonicalize_identical_module_copies(loader, [])

    # On base code: N*(N-1)/2 = 190 calls (each module scans all candidates)
    # On fixed code: 0 calls (each module is in its own (basename, text) group)
    # We assert a generous upper bound that base code would never satisfy.
    assert call_count <= N, (
        f"expected at most {N} _same_loaded_module_copy calls for {N} "
        f"distinct modules, got {call_count} — the pairwise O(M²) scan "
        f"is still present"
    )


def test_pairwise_calls_with_actual_duplicates(monkeypatch):
    """When duplicates exist, calls scale with group sizes, not total M².

    With N pairs of identical modules (2N total), the base code does
    O((2N)²) comparisons. The fix only compares within each (basename, text)
    group — O(N) groups of size 2, so O(N) comparisons.
    """
    N = 10
    modules = []
    sources = {}
    for i in range(N):
        text = f"fn shared_{i}() -> Int {{ return {i} }}\n"
        for copy in ("a", "b"):
            path = f"/proj/{copy}{i}/mod{i}.rvl"
            mod = _make_module(path)
            modules.append(mod)
            sources[path] = text

    loader = _make_loader(modules, sources=sources)

    call_count = 0
    real_fn = _same_loaded_module_copy

    def counting_fn(loader_arg, left, right):
        nonlocal call_count
        call_count += 1
        return real_fn(loader_arg, left, right)

    monkeypatch.setattr(
        "revl.compiler._same_loaded_module_copy", counting_fn
    )

    _canonicalize_identical_module_copies(loader, [])

    # On base code: (2N)*(2N-1)/2 = 190 calls for N=10
    # On fixed code: N calls (one comparison per duplicate pair)
    # Generous upper bound: 2*N (each group of 2 does at most 1 comparison,
    # plus some slack for the first module in each group)
    assert call_count <= 2 * N, (
        f"expected at most {2 * N} calls for {N} duplicate pairs, got {call_count}"
    )

    # Verify correctness: each "b" copy should be canonicalized to its "a"
    for i in range(N):
        a_path = f"/proj/a{i}/mod{i}.rvl"
        b_path = f"/proj/b{i}/mod{i}.rvl"
        assert loader._cache[b_path] is loader._cache[a_path], (
            f"duplicate pair {i} was not canonicalized"
        )


def test_source_inspection_uses_keyed_groups():
    """Verify the fix is present by inspecting the function source."""
    import inspect
    from revl.compiler import _canonicalize_identical_module_copies as fn

    src = inspect.getsource(fn)
    assert "candidates_by_key" in src, (
        "expected `candidates_by_key` dict in _canonicalize_identical_module_copies; "
        "the (basename, text)-keyed grouping should be present"
    )
    assert "candidates_by_key.setdefault" in src, (
        "expected `candidates_by_key.setdefault` grouping logic in source"
    )
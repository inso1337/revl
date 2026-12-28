"""PERF-57: operator_uses result is cached per absolute path (issue #4406).

`_ModuleLoader._operator_use` called `_operator_text.operator_uses` on every
`use` resolution, re-parsing the operator's full file text each time. A module
with k `use`s cost k full re-parses of the same text per compile. The result
is now cached on the loader per absolute path, matching the existing
`_trusted` cache pattern used by `delta_for`.

These tests count calls to `_operator_text.operator_uses` across repeated
`_operator_use` invocations for the same importer: without the cache every
call re-parses; with it only the first does.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import operator_text as _operator_text  # noqa: E402
from revl.compiler import _ModuleLoader  # noqa: E402
from revl.parser import UseDecl  # noqa: E402

_OPERATOR_TEXT = 'use "stdlib/str.rvl" { upper }\nuse "stdlib/list.rvl" { map }\n'


def _make_use(path: str) -> UseDecl:
    return UseDecl(path=path, names=None, alias=None, line=1)


def test_operator_uses_cached_per_importer_path(monkeypatch, tmp_path):
    """Repeated _operator_use calls for the same importer parse the operator's
    text at most once."""
    importer = str(tmp_path / "base.rvl")
    call_count = 0
    real_operator_uses = _operator_text.operator_uses

    def counting_operator_uses(operator_text, filename):
        nonlocal call_count
        call_count += 1
        return real_operator_uses(operator_text, filename)

    monkeypatch.setattr(_operator_text, "operator_uses", counting_operator_uses)

    loader = _ModuleLoader(operator_sources={importer: _OPERATOR_TEXT})

    use_a = _make_use("stdlib/str.rvl")
    use_b = _make_use("stdlib/list.rvl")
    use_c = _make_use("stdlib/str.rvl")

    assert loader._operator_use(importer, use_a) is True
    assert loader._operator_use(importer, use_b) is True
    assert loader._operator_use(importer, use_c) is True

    assert call_count == 1, (
        f"operator_uses called {call_count} times across 3 _operator_use calls "
        f"for the same importer; caching should limit it to 1")


def test_operator_uses_cache_keyed_on_importer_path(monkeypatch, tmp_path):
    """Different importers have independent cache entries: each importer's
    operator text is parsed once, not shared across paths."""
    importer_a = str(tmp_path / "a.rvl")
    importer_b = str(tmp_path / "b.rvl")
    operator_a = 'use "stdlib/str.rvl" { upper }\n'
    operator_b = 'use "stdlib/list.rvl" { map }\n'

    call_count = 0
    real_operator_uses = _operator_text.operator_uses

    def counting_operator_uses(operator_text, filename):
        nonlocal call_count
        call_count += 1
        return real_operator_uses(operator_text, filename)

    monkeypatch.setattr(_operator_text, "operator_uses", counting_operator_uses)

    loader = _ModuleLoader(operator_sources={
        importer_a: operator_a,
        importer_b: operator_b,
    })

    assert loader._operator_use(importer_a, _make_use("stdlib/str.rvl")) is True
    assert loader._operator_use(importer_a, _make_use("stdlib/str.rvl")) is True
    assert loader._operator_use(importer_b, _make_use("stdlib/list.rvl")) is True
    assert loader._operator_use(importer_b, _make_use("stdlib/list.rvl")) is True

    assert call_count == 2, (
        f"operator_uses called {call_count} times for 2 distinct importers "
        f"(2 calls each); expected exactly 2 (one per importer)")


def test_operator_uses_cache_negative_result(monkeypatch, tmp_path):
    """A `use` path NOT in the operator's text is also cached: the negative
    lookup does not re-parse on every call."""
    importer = str(tmp_path / "base.rvl")
    call_count = 0
    real_operator_uses = _operator_text.operator_uses

    def counting_operator_uses(operator_text, filename):
        nonlocal call_count
        call_count += 1
        return real_operator_uses(operator_text, filename)

    monkeypatch.setattr(_operator_text, "operator_uses", counting_operator_uses)

    loader = _ModuleLoader(operator_sources={importer: _OPERATOR_TEXT})

    unknown_use = _make_use("stdlib/nonexistent.rvl")
    assert loader._operator_use(importer, unknown_use) is False
    assert loader._operator_use(importer, unknown_use) is False
    assert loader._operator_use(importer, unknown_use) is False

    assert call_count == 1, (
        f"operator_uses called {call_count} times across 3 negative lookups; "
        f"caching should limit it to 1")


def test_operator_uses_cache_absent_importer(monkeypatch, tmp_path):
    """An importer with no operator text returns False without parsing."""
    importer = str(tmp_path / "base.rvl")
    other = str(tmp_path / "other.rvl")
    call_count = 0
    real_operator_uses = _operator_text.operator_uses

    def counting_operator_uses(operator_text, filename):
        nonlocal call_count
        call_count += 1
        return real_operator_uses(operator_text, filename)

    monkeypatch.setattr(_operator_text, "operator_uses", counting_operator_uses)

    loader = _ModuleLoader(operator_sources={other: _OPERATOR_TEXT})

    assert loader._operator_use(importer, _make_use("stdlib/str.rvl")) is False
    assert loader._operator_use(importer, _make_use("stdlib/str.rvl")) is False

    assert call_count == 0, (
        f"operator_uses called {call_count} times for an importer with no "
        f"operator text; expected 0")

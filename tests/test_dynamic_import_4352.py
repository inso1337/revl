"""Fix #4352: detect dynamic-import bypasses in user @py body import check.

`_check_user_py_body_imports` scanned only `ast.Import`/`ast.ImportFrom`
nodes. Dynamic imports — `__import__("revl_fs_workspace")` and
`importlib.import_module("runtime")` — are `ast.Call` nodes that walked
straight past the check, letting user-origin `@py` bodies reach backend
modules with no pin, no jail, and no audit provenance.

The fix adds `_dynamic_import_name()`, which extracts the module name from
`__import__("name")` and `importlib.import_module("name")` calls when the
first argument is a string literal, and extends the walk to check these
against the backend module set.

These tests verify:
1. `__import__` with a backend module name is refused.
2. `importlib.import_module` with a backend module name is refused.
3. Regular `import` statements are still refused (unchanged).
4. Non-backend dynamic imports are still admitted.
5. Non-literal dynamic import arguments are not detectable (admitted).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402


def _compile(source: str):
    return compile_source(source)


def test_dunder_import_backend_refused():
    """__import__ with a backend module name is refused."""
    source = 'extern pure fn g() -> Int = @py { return __import__("revl_fs_workspace") }'
    try:
        _compile(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "revl_fs_workspace" in str(e)
        assert "imports backend module" in str(e)


def test_importlib_import_module_backend_refused():
    """importlib.import_module with a backend module name is refused."""
    source = (
        'extern pure fn g() -> Int = @py { '
        'import importlib; return importlib.import_module("runtime") }'
    )
    try:
        _compile(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "runtime" in str(e)
        assert "imports backend module" in str(e)


def test_dunder_import_submodule_backend_refused():
    """__import__ with a dotted backend module path is refused."""
    source = 'extern pure fn g() -> Int = @py { return __import__("revl_net.sub") }'
    try:
        _compile(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "revl_net" in str(e)


def test_regular_import_still_refused():
    """Regular import statements are still refused (unchanged behavior)."""
    source = 'extern pure fn g() -> Int = @py { import revl_fs_workspace; return 1 }'
    try:
        _compile(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "revl_fs_workspace" in str(e)


def test_import_from_still_refused():
    """from-import statements are still refused (unchanged behavior)."""
    source = 'extern pure fn g() -> Int = @py { from revl_net import get; return 1 }'
    try:
        _compile(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "revl_net" in str(e)


def test_non_backend_dunder_import_admitted():
    """__import__ with a non-backend module name is admitted."""
    source = 'extern pure fn g() -> Int = @py { return len(__import__("json").dumps({})) }'
    ir = _compile(source)
    assert ir is not None


def test_non_backend_importlib_admitted():
    """importlib.import_module with a non-backend module name is admitted."""
    source = (
        'extern pure fn g() -> Int = @py { '
        'import importlib; return len(importlib.import_module("json").dumps({})) }'
    )
    ir = _compile(source)
    assert ir is not None


def test_non_literal_dunder_import_admitted():
    """__import__ with a computed (non-literal) name is not statically detectable."""
    source = (
        'extern pure fn g() -> Int = @py { '
        'name = "revl_fs" + "_workspace"; return __import__(name) }'
    )
    # Non-literal args return None from _dynamic_import_name — not detectable
    ir = _compile(source)
    assert ir is not None


def test_dynamic_import_non_call_nodes_ignored():
    """Non-Call AST nodes are not affected by the dynamic import check."""
    source = 'extern pure fn g() -> Int = @py { x = "__import__"; return 1 }'
    ir = _compile(source)
    assert ir is not None


def test_source_inspection_has_dynamic_check():
    """Verify the dynamic import detection is present."""
    import inspect
    from revl.compiler import _dynamic_import_name, _check_user_py_body_imports

    helper_src = inspect.getsource(_dynamic_import_name)
    assert "__import__" in helper_src
    assert "import_module" in helper_src

    check_src = inspect.getsource(_check_user_py_body_imports)
    assert "_dynamic_import_name" in check_src
"""Fix #4662: extern fn declarations refuse duplicate parameter names.

The frontend refused duplicate parameter names in plain `fn` declarations
(src/revl/lower.py:2552) but admitted the same shape in `extern fn` declarations.
The py emitter then wrote the parameter list verbatim into a `def`,
producing syntactically invalid Python (`def g(x, x):` — SyntaxError:
duplicate argument).

The fix adds the same duplicate-parameter check to `_lower_externs`,
matching the plain-fn pattern. The error is raised at the parameter's
line with the message `duplicate parameter `<name>` in extern <fn>`.

These tests verify:
1. Duplicate params in extern fn are refused with the right message.
2. Valid extern fn declarations still compile.
3. The plain-fn check is unchanged.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402


def test_extern_duplicate_params_refused():
    """extern fn with duplicate parameter names is refused."""
    source = "extern pure fn g(x: Int, x: Str) -> Int = @py { return 1 }"
    try:
        compile_source(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        msg = str(e)
        assert "duplicate parameter" in msg
        assert "x" in msg
        assert "extern g" in msg


def test_extern_duplicate_params_different_types_refused():
    """Duplicate names with different types are still refused."""
    source = "extern pure fn g(x: Int, x: Str, y: Bool) -> Int = @py { return 1 }"
    try:
        compile_source(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "duplicate parameter" in str(e)
        assert "x" in str(e)


def test_extern_valid_params_accepted():
    """extern fn with distinct parameter names compiles."""
    source = "extern pure fn g(x: Int, y: Str) -> Int = @py { return 1 }"
    ir = compile_source(source)
    assert ir is not None


def test_extern_no_params_accepted():
    """extern fn with no parameters compiles."""
    source = "extern pure fn g() -> Int = @py { return 1 }"
    ir = compile_source(source)
    assert ir is not None


def test_extern_single_param_accepted():
    """extern fn with one parameter compiles."""
    source = "extern pure fn g(x: Int) -> Int = @py { return x }"
    ir = compile_source(source)
    assert ir is not None


def test_plain_fn_duplicate_still_refused():
    """The existing plain-fn duplicate check is unchanged."""
    source = "fn f(x: Int, x: Int) -> Int = x"
    try:
        compile_source(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "duplicate parameter" in str(e)


def test_extern_duplicate_acquire_refused():
    """Duplicate params in acquire extern are also refused."""
    source = (
        "extern acquire fn open(x: Str, x: Int) -> Handle "
        "undo close(result) = @py { return null }"
    )
    try:
        compile_source(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "duplicate parameter" in str(e)


def test_extern_duplicate_emission_refused():
    """Duplicate params in emission extern are also refused."""
    source = (
        "extern emission fn tell(x: Str, x: Str) -> Unit "
        "= @py { return None }"
    )
    try:
        compile_source(source)
        raise AssertionError("should have raised RevlError")
    except RevlError as e:
        assert "duplicate parameter" in str(e)


def test_source_inspection_has_check():
    """Verify the duplicate-param check is in _lower_externs."""
    import inspect
    from revl.lower import _lower_externs

    src = inspect.getsource(_lower_externs)
    assert "duplicate parameter" in src, (
        "expected `duplicate parameter` check in _lower_externs source"
    )
    assert "_extern_param_names" in src, (
        "expected `_extern_param_names` set in _lower_externs source"
    )
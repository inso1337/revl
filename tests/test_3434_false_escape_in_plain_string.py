"""A plain string holding `\\n`, `\\t` or `\\r` is refused (issue #3434, slice 2).

A plain `"..."` or `'...'` string has two escapes, `\\"` (or `\\'`) and `\\\\`.
`"a\\nb"` used to compile to the four characters `a`, `\\`, `n`, `b`: the
author meant a line break and got a backslash and a letter, with nothing said.
The lexer now refuses `\\n`, `\\t` and `\\r` in a plain string with code
`FALSE_ESCAPE` (category `lex`), the line and column, and the spellings that
work: a backtick template over two lines, a `\"\"\"...\"\"\"` block, or
`str_newline()`; `\\\\n` for a real backslash and `n`. Triple-quoted strings,
templates and host bodies are not affected.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl import diagnostics as dg  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.test import run_py  # noqa: E402

# Line 3; the backslash is the 30th character on it.
_DOUBLE = '// one\n// two\npub fn f() -> Str { return "a\\nb" }\n'
_SINGLE = "// one\n// two\npub fn f() -> Str { return 'a\\nb' }\n"


def _refusal(source: str) -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(source, "f.rvl")
    return excinfo.value


def _ok(source: str) -> dict:
    return compile_source(source, "f.rvl")


@pytest.mark.parametrize("source", [_DOUBLE, _SINGLE], ids=["double", "single"])
def test_backslash_n_in_a_plain_string_is_refused_with_line_and_column(source):
    error = _refusal(source)
    assert error.code == "FALSE_ESCAPE"
    assert error.category == "lex"
    assert error.line == 3
    assert str(error).startswith("f.rvl:3: a plain string holds `\\n` at column 30,")
    hint = error.hint or ""
    assert "backtick template" in hint
    assert '"""' in hint
    assert "str_newline()" in hint
    assert "`\\\\n`" in hint
    assert error.plain and "str_newline()" in error.plain
    record = dg.classify(error)
    assert record["code"] == "FALSE_ESCAPE"


@pytest.mark.parametrize("escape, fix", [("t", "str_tab()"), ("r", "str_char(13)")])
def test_tab_and_carriage_return_are_refused_with_their_own_fix(escape, fix):
    error = _refusal(f'pub fn f() -> Str {{ return "a\\{escape}b" }}\n')
    assert error.code == "FALSE_ESCAPE"
    assert f"`\\{escape}`" in str(error)
    assert fix in (error.hint or "")
    assert f"`\\\\{escape}`" in (error.hint or "")


def test_an_escaped_backslash_then_n_compiles_to_four_characters():
    ir = _ok('test "four" { let s = "a\\\\nb" assert s.length() == 4 }\n')
    verdict, detail = run_py(ir)
    assert verdict == "pass", detail


def test_a_triple_quoted_backslash_n_is_unchanged():
    ir = _ok('test "verbatim" { let s = """a\\nb""" assert s.length() == 4 }\n')
    verdict, detail = run_py(ir)
    assert verdict == "pass", detail


def test_the_two_escapes_are_unchanged():
    ir = _ok('test "esc" { let a = "a\\\\b" let q = "a\\"b" '
             'assert a.length() == 3 assert q.length() == 3 }\n')
    verdict, detail = run_py(ir)
    assert verdict == "pass", detail


def test_a_backslash_outside_the_set_compiles():
    # a regex class: `\d` is not one of `\n`, `\t`, `\r`
    _ok('pub fn pattern() -> Str { return "\\d+" }\n')


def test_a_host_body_keeps_its_own_escapes():
    _ok('extern pure fn host_line() -> Str = @py {\n    return "a\\nb"\n}\n')


def test_explain_answers_for_the_code():
    record = dg.explain("FALSE_ESCAPE")
    assert record["ok"], record
    assert "str_newline()" in (record.get("fix") or "")


# ---------------------------------------------------------- the self-host gate
# `selfhost/lower.rvl`'s `admit_src` (the native gate) lexes with
# `selfhost/lexer.rvl`, which stops at an `error` token carrying the reference's
# sentence; the gate's wire is `FALSE_ESCAPE|<the reference's message>`.

@pytest.fixture(scope="module")
def lower_ns():
    import importlib.util
    import types

    from _compiled_ir import compiled_ir

    ir = compiled_ir(ROOT / "selfhost" / "lower.rvl")
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_lower_3434", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_lower.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def gate(lower_ns):
    return lower_ns["admit_src"]


@pytest.mark.parametrize("source", [
    _DOUBLE,
    _SINGLE,
    'fn f() -> Str { return "tab\\there" }\n',
    'fn f() -> Str = "x\\r"\n',
], ids=["double-n", "single-n", "tab", "cr"])
def test_the_native_gate_refuses_with_the_reference_message(gate, source):
    error = _refusal(source)
    assert gate(source) == f"FALSE_ESCAPE|{error.message}"


def test_the_native_gate_admits_an_escaped_backslash(gate):
    source = 'fn f() -> Str { return "a\\\\nb" }\n'
    _ok(source)
    assert gate(source) == ""


# ------------------------------------------- an in-tree site the census found
# `span_text` in selfhost/lower.rvl tested a token gap for `"\n"`, which never
# held a backslash-n, so an assertion spanning lines kept its line break in the
# self-host IR's `source` where the reference shows one space. It now tests for
# a real line break.

def _assert_sources(value, out):
    if isinstance(value, dict):
        if value.get("step") == "assert" and "source" in value:
            out.append(value["source"])
        for item in value.values():
            _assert_sources(item, out)
    elif isinstance(value, list):
        for item in value:
            _assert_sources(item, out)
    return out


def test_the_self_host_quotes_a_multi_line_assert_on_one_line(lower_ns):
    import json

    source = 'test "t" {\n  let a = 1\n  assert a ==\n    1\n}\n'
    native = _assert_sources(json.loads(lower_ns["lower_to_ir"](source)), [])
    reference = _assert_sources(_ok(source), [])
    assert reference == ["a == 1"]
    assert native == reference

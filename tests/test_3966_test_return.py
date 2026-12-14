"""A test body that returns a value is refused at check time - issue #3966.

A test fails only when an `assert` fails, so a block written as a Bool check
(`return false`, or `if (!chk(1, 2)) { return false }` then `return true`)
checked nothing and `revl test` counted it as passed. The parser now refuses
`return <value>` anywhere in a `test` or `prop test` body with the code
`TEST_FORM` and a sentence naming `assert`. A bare `return` still ends a test
early, and a `return` in a helper `fn` the test calls is untouched. The
self-host gate refuses the same programs with the same sentence.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402

MESSAGE = "a test body cannot return a value"

RETURNS_FALSE = 'test "returns false" {\n  return false\n}\n'
RETURNS_CHECK = (
    "fn chk(a: Int, b: Int) -> Bool { return a == b }\n"
    'test "returns check" {\n'
    "  if (!chk(1, 2)) { return false }\n"
    "  return true\n"
    "}\n")
RETURNS_IN_PROP = 'prop test "p" (a: Int) {\n  assert a == a\n  return true\n}\n'
RETURNS_IN_LOOP = (
    'test "loop" {\n  for (i of [1, 2]) {\n    if (i > 1) { return i }\n  }\n}\n')

BARE_RETURN = (
    'test "bare" {\n  let x = 1\n  if (x > 0) { return }\n  assert x == 1\n}\n')
HELPER_RETURNS = (
    "fn chk(a: Int, b: Int) -> Bool { return a == b }\n"
    'test "uses a helper" {\n  assert chk(1, 1)\n}\n')

REFUSED = {
    "returns-false": RETURNS_FALSE,
    "returns-check": RETURNS_CHECK,
    "prop-test": RETURNS_IN_PROP,
    "nested-in-a-loop": RETURNS_IN_LOOP,
}
ADMITTED = {"bare-return": BARE_RETURN, "helper-fn-return": HELPER_RETURNS}


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_test_that_returns_a_value_is_refused_naming_assert(name):
    with pytest.raises(RevlError) as excinfo:
        compile_source(REFUSED[name], "t.rvl")
    refused = excinfo.value
    assert refused.message == MESSAGE
    assert refused.code == "TEST_FORM"
    assert "`assert <condition>`" in refused.hint
    assert "`assert`" in refused.plain


@pytest.mark.parametrize("name", sorted(ADMITTED))
def test_a_bare_return_and_a_helper_return_stay_admitted(name):
    compile_source(ADMITTED[name], "t.rvl")


def _selfhost_admit():
    ir = compiled_ir(ROOT / "selfhost" / "lower.rvl")
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_lower_3966", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_lower.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace["admit_src"]


@pytest.fixture(scope="module")
def gate():
    return _selfhost_admit()


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_the_selfhost_gate_refuses_with_the_reference_sentence(gate, name):
    assert gate(REFUSED[name]) == "BAD|" + MESSAGE


@pytest.mark.parametrize("name", sorted(ADMITTED))
def test_the_selfhost_gate_admits_what_the_reference_admits(gate, name):
    assert gate(ADMITTED[name]) == ""

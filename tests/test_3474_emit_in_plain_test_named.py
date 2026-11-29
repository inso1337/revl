"""`emit` inside a plain `test` block is refused by name, pointing at
`lifecycle test` - issue #3474.

Before the fix, both the `let n = emit touch()` and the statement form
`emit touch()` fell through to the generic "unexpected expression in fn
body", which names neither `emit` nor `test`, while `load`/`call` in the same
body already got "`<word>` is only allowed in a `lifecycle test` body".

The reference parser now raises the named refusal anywhere inside a plain
`test` body (a `_plain_test_depth` flag around the body parse, checked in
`_unary`'s `emit` arm - covering statement form, `let` RHS, and nested
positions), and the self-host gate mirrors it in `stmt_parse_scan` (any `emit`
token inside a plain-`test` frame), so gate and reference agree byte-for-byte.

Scope note: `emit` in a module `fn` body keeps its existing generic refusal
("unexpected expression in fn body") - a fn body is not a test, and the
lifecycle-test hint would be wrong there.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402
from revl.errors import RevlError  # noqa: E402


def _emitted() -> dict:
    ir = compiled_ir(ROOT / "selfhost" / "lower.rvl")
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_lower_3474", ROOT / "backends" / "python" / "emit.py")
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
def gate():
    return _emitted()["admit_src"]


EXTERN = (
    "pub extern emission[store] fn touch() -> Int\n"
    "  = @py { return 1 }\n"
    "  = @ts { return 1 }\n"
)

LET_RHS = EXTERN + 'test "t" {\n  let n = emit touch()\n  assert n == 1\n}\n'
STMT = EXTERN + 'test "t" {\n  emit touch()\n}\n'
NESTED = EXTERN + 'test "t" {\n  if (true) {\n    let n = emit touch()\n    assert n == 1\n  }\n}\n'

PLAIN_NO_EMIT = EXTERN + 'test "t" {\n  let n = 1\n  assert n == 1\n}\n'
FN_BODY = (EXTERN.replace("pub extern", "extern")
           + 'fn f() -> Int { return emit touch() }\n')

NAMED = "`emit` is only allowed in a `lifecycle test` body"


@pytest.mark.parametrize("src", [LET_RHS, STMT, NESTED],
                         ids=["let-rhs", "statement", "nested-if"])
def test_emit_in_plain_test_is_refused_by_name_on_both_trees(gate, src):
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "case.rvl")
    assert excinfo.value.message == NAMED
    # the gate's parse-stage wire is BAD|<the same sentence>
    assert gate(src) == "BAD|" + NAMED


def test_a_plain_test_without_emit_is_admitted_by_both(gate):
    compile_source(PLAIN_NO_EMIT, "ok.rvl")
    assert gate(PLAIN_NO_EMIT) == ""


def test_emit_in_a_module_fn_body_keeps_its_existing_message(gate):
    """Out of #3474's scope: a fn body is not a test, so the lifecycle-test
    hint would be wrong there; the reference keeps the generic refusal."""
    with pytest.raises(RevlError) as excinfo:
        compile_source(FN_BODY, "fn.rvl")
    assert excinfo.value.message == "unexpected expression in fn body"

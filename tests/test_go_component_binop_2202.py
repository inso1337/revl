"""The go component renderer and the v3 renderer agree on each binary operator.

`backends/go/emit.py` renders expressions twice: `_expr` for a component or
provide-method body and `_go_v3_expr` for a v3 `fn` body. Both render a `bin`
node through `_binop` (issue #2202). This file pins the places where the two
used to disagree, as stage 2 of #2202 found them.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _backend_import import backend_emitter  # noqa: E402

emit = backend_emitter("go")


def _var(name: str) -> dict:
    return {"kind": "var", "name": name}


def test_unannotated_division_is_true_division_in_both_renderers():
    """A `/` whose operand types the lowering could not determine carries no
    `operands` annotation. `/` is true division whatever the operands
    (docs/arithmetic.md), so the v3 renderer routes it through `revlDiv`; the
    component renderer wrote Go's `/`, which is integer division on two ints."""
    node = {"kind": "bin", "op": "/", "left": _var("a"), "right": _var("b")}
    env = emit._Env(binds={"a", "b"}, reqs=set(), config_fields=set())
    v3 = emit._V3GoCtx({}, [], [])
    assert emit._go_v3_expr(node, v3) == "revlDiv(a, b)"
    assert emit._expr(node, env) == "revlDiv(a, b)"


LIST_EQ_PROVIDE = """
service S { fn same(a: List[Int], b: List[Int]) -> Bool }
component C provides s: S { provide s { fn same(a, b) { return a == b } } }
"""

LIST_EQ_FN = """
pub fn same(a: List[Int], b: List[Int]) -> Bool { return a == b }
"""


def test_list_equality_in_a_provide_method_is_structural_as_in_a_fn():
    """revl `==` is structural (syntax-2.0 §3.4). Go `==` on two slices does
    not build ("slice can only be compared to nil"). The v3 renderer sends a
    non-scalar `==` through `revlEq`; the component renderer wrote Go's `==`."""
    from revl import compile_source

    fn_code = emit.emit(compile_source(LIST_EQ_FN, "t.rvl"))
    assert "return revlEq(a, b)" in fn_code

    code = emit.emit(compile_source(LIST_EQ_PROVIDE, "t.rvl"))
    assert "return revlEq(a, b)" in code
    assert "return (a == b)" not in code
    assert "func revlEq(a, b any) bool { return reflect.DeepEqual(a, b) }" in code
    imports = code.split("import (", 1)[1].split(")", 1)[0]
    assert imports.count('"reflect"') == 1

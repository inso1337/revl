"""A provide method spells the Int32 bit operators as a module `fn` does.

The python tier has two expression renderers: the module `_expr` for a `fn`
body and `_ComponentEmitter._expr` for a component body. Both render a `bin`
node through `_binop` (issue #2202). The component one used to stop at the
host operator table, so `a << b` inside a `provide` method failed to emit
("unsupported binary operator '<<'") while the same expression in a `fn`
emitted the wrapped, count-masked shift. This file pins that both strata
write the same text for each of `& | ^ >> <<`.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests", ROOT / "backends" / "python"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _backend_import import backend_emitter  # noqa: E402
from revl import compile_source  # noqa: E402

emit = backend_emitter("python")

#: The operator and the return line the module `fn` renderer writes for it.
BIT_OPS = {
    "&": "return (a & b)",
    "|": "return (a | b)",
    "^": "return (a ^ b)",
    ">>": "return (a >> (b & 31))",
    "<<": "return _revl_i32_wrap(a << (b & 31))",
}


def _provide_source(op: str) -> str:
    return (
        "service Bits { fn f(a: Int32, b: Int32) -> Int32 }\n"
        "component B provides bits: Bits {\n"
        f"  provide bits {{ fn f(a, b) {{ return a {op} b }} }}\n"
        "}\n"
    )


def _fn_source(op: str) -> str:
    return f"pub fn f(a: Int32, b: Int32) -> Int32 {{ return a {op} b }}\n"


def _return_lines(code: str) -> list[str]:
    return [line.strip() for line in code.splitlines()
            if line.strip().startswith("return (a ")
            or line.strip().startswith("return _revl_i32_wrap(a ")]


@pytest.mark.parametrize("op", sorted(BIT_OPS))
def test_provide_method_bit_operator_matches_fn(op):
    fn_code = emit.emit(compile_source(_fn_source(op), "t.rvl"))
    assert _return_lines(fn_code) == [BIT_OPS[op]]

    provide_code = emit.emit(compile_source(_provide_source(op), "t.rvl"))
    assert _return_lines(provide_code) == [BIT_OPS[op]]
    compile(provide_code, "<provide>", "exec")


def test_provide_method_shift_left_brings_its_wrap_helper():
    code = emit.emit(compile_source(_provide_source("<<"), "t.rvl"))
    assert "def _revl_i32_wrap(v):" in code

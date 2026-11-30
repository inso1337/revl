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

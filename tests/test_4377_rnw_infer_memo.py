"""Issue #4377 (PERF-28, the refuse_nested_widening half): the constructor
walk re-inferred every descendant subtree once per ancestor.

`refuse_nested_widening` enters a constructor written at the check site and
judges its parts on their own — but each recursion level called
`infer_ast(child, ...)`, which walks the child's WHOLE subtree, and then
recursed into that child, which re-inferred its own subtree again. A
constructor nested D deep therefore cost O(D^2) non-raising inferences:
measured on `total([[...[x]...]])` with an `Int` value at the bottom,
depth 80 cost 6724 `infer_ast` calls and depth 150 cost 23104 on the base.

The walk now keeps non-raising inference answers for its duration
(`with infer_memo():` around the children loop). The walk never mutates
`tenv`/`types` — the memo's documented soundness condition — every
inference in it is non-raising (filename None), so no diagnostic moves,
and the scope is re-entrant, so inside lower.py's own `infer_memo()` it
simply shares the outer memo. Measured after the fix: depth 80 costs 562
calls, depth 150 costs 1052 — linear, with byte-identical verdicts and
diagnostic messages over the whole nested-widening program battery.

The scaling test asserts a call-count RATIO (deterministic, not wall
time): compiling the depth-80 constructor must cost less than 3x the
depth-40 one. The base's quadratic walk costs ~3.8x and fails; the fixed
walk costs ~2x and passes.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError  # noqa: E402
from revl.compiler import compile_source  # noqa: E402


def _ctor_arg_program(depth: int) -> str:
    """`total` expects List^depth[Float]; the argument is a nested list
    literal constructor with an Int value at the bottom — the shape that
    walks the constructor recursion at every level."""
    ty = "Float"
    for _ in range(depth):
        ty = f"List[{ty}]"
    val = "x"
    for _ in range(depth):
        val = f"[{val}]"
    return (f"fn total(xs: {ty}) -> Float {{ return 0.0 }}\n"
            f"fn main(x: Int) -> Float {{\n  return total({val})\n}}\n")


def _list_arg_program(depth: int) -> str:
    """A List^depth[Int] VALUE passed where List^depth[Float] is declared —
    the refusing shape (only a bare value widens)."""
    ty_f = "Float"
    ty_i = "Int"
    for _ in range(depth):
        ty_f = f"List[{ty_f}]"
        ty_i = f"List[{ty_i}]"
    val = "1"
    for _ in range(depth):
        val = f"[{val}]"
    return (f"fn total(xs: {ty_f}) -> Float {{ return 0.0 }}\n"
            f"fn main() -> Float {{\n  let ns: {ty_i} = {val}\n"
            f"  return total(ns)\n}}\n")


def _count_infer_ast(monkeypatch, src: str) -> int:
    """Compile `src` while counting every `infer_ast` call."""
    import revl.typecheck as tc  # noqa: PLC0415

    real = tc.infer_ast
    calls = {"n": 0}

    def counting(expr, tenv, types, filename=None):
        calls["n"] += 1
        return real(expr, tenv, types, filename)

    monkeypatch.setattr(tc, "infer_ast", counting)
    try:
        compile_source(src, "m.rvl")
    except RevlError:
        pass
    return calls["n"]


def test_constructor_walk_inference_scales_linearly(monkeypatch):
    shallow = _count_infer_ast(monkeypatch, _ctor_arg_program(40))
    deep = _count_infer_ast(monkeypatch, _ctor_arg_program(80))
    # Quadratic walk: ~3.8x on the base. Memoised walk: ~2x.
    assert deep < 3 * shallow, (
        f"PERF-28: depth-80 compile cost {deep} infer_ast calls vs "
        f"{shallow} at depth 40 — the constructor walk is still superlinear")


def test_deep_constructor_verdict_unchanged():
    # The deep constructor program is admitted (scalar widening at the
    # leaf) on both sides — the fix must not change any verdict.
    compile_source(_ctor_arg_program(40), "ctor.rvl")


def test_deep_list_arg_refusal_message_unchanged():
    with pytest.raises(RevlError) as excinfo:
        compile_source(_list_arg_program(10), "arg.rvl")
    assert "only a bare value widens" in str(excinfo.value)


def test_memo_scope_does_not_leak():
    import revl.typecheck as tc  # noqa: PLC0415

    compile_source(_ctor_arg_program(10), "leak.rvl")
    assert not tc.infer_memo_active()

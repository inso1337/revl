"""A long chain of one operator loads and runs on the python tier (issue #3403).

`a + b + c + ...` lowers to a left-deep tree. The python emitter used to give
every operand one more bracket level, so a chain of ~100 bounded `+` was
accepted by the compiler and then refused at load by CPython's own parser
(`MemoryError: Parser stack overflowed`), and at 1000 operands the emitter's
own IR walkers raised `RecursionError` before any text was written. The
language states no bound on a chain, so neither may this tier's text.

Each case compiles a 1000-operand chain from source, emits it, loads the
module with the host's `compile` and calls the function. The chain's bracket
depth is pinned too: it must not grow with the chain.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from _backend_import import backend_emitter  # noqa: E402
from revl import compile_source  # noqa: E402

N = 1000

CASES = {
    # bounded Int arithmetic: every step is range-checked inline
    "int_plus": ("Int", "1", "+", N + 1),
    # plain Str concat
    "str_concat": ("Str", '"a"', "+", "a" * (N + 1)),
    # `&&` keeps its short-circuit: all true, so every operand is read
    "bool_and": ("Bool", "true", "&&", True),
}


def _bracket_depth(text: str) -> int:
    depth = deepest = 0
    for ch in text:
        if ch in "([{":
            depth += 1
            deepest = max(deepest, depth)
        elif ch in ")]}":
            depth -= 1
    return deepest


def _chain_module(ret: str, lit: str, op: str, n: int) -> tuple[str, dict]:
    src = f"fn chain() -> {ret} = " + f"{lit} {op} " * n + lit + "\n"
    text = backend_emitter("python").emit(compile_source(src, "chain_3403.rvl"))
    namespace: dict = {}
    exec(compile(text, "chain_3403.py", "exec"), namespace)
    return text, namespace


def _chain_body(text: str) -> str:
    lines = text.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("def chain("))
    return lines[at + 1]


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_1000_operand_chain_loads_and_runs(case):
    ret, lit, op, want = CASES[case]
    text, namespace = _chain_module(ret, lit, op, N)
    assert namespace["chain"]() == want


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_chain_bracket_depth_does_not_grow_with_the_chain(case):
    ret, lit, op, _ = CASES[case]
    short = _bracket_depth(_chain_body(_chain_module(ret, lit, op, 40)[0]))
    long = _bracket_depth(_chain_body(_chain_module(ret, lit, op, 200)[0]))
    assert long == short, (case, short, long)


def test_a_bounded_chain_still_traps_at_the_overflowing_step():
    """The flat Int chain checks every intermediate, as the nested one did:
    `MAX + 1 - 1 ...` overflows at the first step and must fault, though the
    whole chain's value would be back in range."""
    src = ("fn chain(a: Int) -> Int = a + 1" + " - 1" * 20 + "\n")
    text = backend_emitter("python").emit(compile_source(src, "trap_3403.rvl"))
    namespace: dict = {}
    exec(compile(text, "trap_3403.py", "exec"), namespace)
    assert namespace["chain"](5) == 5 + 1 - 20
    with pytest.raises(Exception) as fault:
        namespace["chain"](2**63 - 1)
    assert "overflow" in str(fault.value).lower()


# ---- chains of every other operator, and mixed ones -------------------------
#
# A chain of `/`, `%`, the bitwise operators, `==` or a mix used to keep one
# bracket level per operand, so ~200 operands failed at load with `SyntaxError:
# too many nested parentheses`. Each case below builds the chain from operand
# values, computes the answer independently in python, and runs the emitted
# function on it.

def _wrap32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v & 0x80000000 else v


def _run(ret: str, params: str, expr: str, *args):
    src = f"fn chain({params}) -> {ret} = {expr}\n"
    text = backend_emitter("python").emit(compile_source(src, "chain_3403.rvl"))
    namespace: dict = {}
    exec(compile(text, "chain_3403.py", "exec"), namespace)
    return text, namespace["chain"](*args)


def _interleave(first: str, ops: list, operands: list) -> str:
    out = [first]
    for op, operand in zip(ops, operands):
        out.append(f" {op} {operand}")
    return "".join(out)


def test_a_float_division_and_multiplication_chain():
    ops = ["/" if i % 3 else "*" for i in range(N)]
    operands = [str(1.0 + (i % 5) * 0.5) for i in range(N)]
    want = 2.0
    for op, operand in zip(ops, operands):
        want = want / float(operand) if op == "/" else want * float(operand)
    text, got = _run("Float", "x: Float", _interleave("x", ops, operands), 2.0)
    assert got == pytest.approx(want, rel=1e-9)
    assert _bracket_depth(_chain_body_of(text)) < 30


def test_an_int_remainder_chain():
    operands = [str(1000003 - 7 * i) for i in range(N)]
    want = 10**12
    for operand in operands:
        want = want % int(operand)
    _, got = _run("Int", "x: Int", _interleave("x", ["%"] * N, operands), 10**12)
    assert got == want


def test_a_remainder_chain_truncates_toward_zero_at_every_step():
    """`%` takes the sign of the dividend (docs/arithmetic.md); python's own
    `%` would floor, so a chain that fell back to the host operator would
    differ on a negative dividend."""
    operands = ["13", "11", "7"] * 8
    _, got = _run("Int", "x: Int", _interleave("x", ["%"] * len(operands), operands), -1000)
    want = -1000
    for operand in operands:
        want = -(abs(want) % int(operand)) if want < 0 else want % int(operand)
    assert got == want and got <= 0


@pytest.mark.parametrize("op", ["&", "|", "^"])
def test_an_int32_bitwise_chain(op):
    values = [(i * 2654435761) % 2**31 for i in range(N)]
    want = 0x5A5A5A5A
    for value in values:
        want = {"&": want & value, "|": want | value, "^": want ^ value}[op]
    operands = [f"({value}).to_int32()" for value in values]
    _, got = _run("Int32", "x: Int32", _interleave("x", [op] * N, operands), 0x5A5A5A5A)
    assert got == _wrap32(want)


def test_a_mixed_operator_chain_keeps_left_to_right_order():
    # `*` and `%` share a precedence level, so the mix is one left spine
    ops = ["*", "%", "*", "*", "%"] * (N // 5)
    operands = [str(2 + (i % 9)) for i in range(len(ops))]
    want = 7
    for op, operand in zip(ops, operands):
        v = int(operand)
        want = want * v if op == "*" else want % v
    _, got = _run("Int", "x: Int", _interleave("x", ops, operands), 7)
    assert got == want


def test_an_equality_chain_compares_the_running_value_not_python_chains():
    """`a == b == c` is a python CHAINED comparison; the language reads it
    left to right as `(a == b) == c`."""
    ops = ["==", "!="] * 40
    _, got = _run("Bool", "x: Bool", _interleave("x", ops, ["true"] * len(ops)), True)
    want = True
    for op in ops:
        want = (want == True) if op == "==" else (want != True)  # noqa: E712
    assert got == want
    _, got = _run("Bool", "x: Bool", "x == false == false == false" + " == true" * 20, False)
    want = False
    for operand in [False, False, False] + [True] * 20:
        want = want == operand
    assert got == want


def test_short_circuit_in_a_mixed_chain_stops_at_the_same_operand():
    """`x == 5 || x == 6 || ...` is a chain on `||` whose bottom step is a
    comparison, so it takes the running-value path. The operand after the
    deciding one must not run: here it indexes past the end of a list."""
    faulting = "xs[9] > 0"
    either = " || ".join(f"x == {i + 5}" for i in range(30)) + f" || {faulting}"
    both = "x != 0 && " + " && ".join(f"x != {i + 1}" for i in range(30)) + f" && {faulting}"
    for expr, deciding, undecided in ((either, 5, 100), (both, 7, 100)):
        _, got = _run("Bool", "x: Int, xs: List[Int]", expr, deciding, [1])
        assert got is (expr is either)
        with pytest.raises(Exception):
            _run("Bool", "x: Int, xs: List[Int]", expr, undecided, [1])


def test_a_chain_inside_a_right_operand_does_not_clobber_the_running_value():
    inner = "(" + _interleave("y", ["/", "*"] * 12, ["2.0"] * 24) + ")"
    expr = _interleave("x", ["/", "*"] * 12, [inner] * 24)
    _, got = _run("Float", "x: Float, y: Float", expr, 3.0, 5.0)
    iv = 5.0
    for i in range(24):
        iv = iv / 2.0 if i % 2 == 0 else iv * 2.0
    want = 3.0
    for i in range(24):
        want = want / iv if i % 2 == 0 else want * iv
    assert got == pytest.approx(want, rel=1e-9)


def test_a_division_chain_keeps_the_ieee_value_at_a_zero_divisor():
    _, got = _run("Float", "x: Float", "x" + " / 1.0" * 20 + " / 0.0", 1.0)
    assert got == float("inf")


def _chain_body_of(text: str) -> str:
    lines = text.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("def chain("))
    return lines[at + 1]


def test_chains_up_to_what_the_compiler_accepts_emit_without_recursion_error():
    """The compiler admits a chain of several thousand operands; the emitter's
    own IR walkers used to raise `RecursionError` from ~4000, with no line to
    name."""
    for ret, params, op, lit in (("Int", "x: Int", "+", "x"),
                                 ("Float", "x: Float", "/", "x"),
                                 ("Bool", "x: Bool", "==", "x")):
        src = f"fn chain({params}) -> {ret} = " + f" {op} ".join([lit] * 5800) + "\n"
        text = backend_emitter("python").emit(compile_source(src, "deep_3403.rvl"))
        compile(text, "deep_3403.py", "exec")


def test_a_provide_method_writes_a_long_mixed_chain_flat():
    src = (
        "service Calc {\n  fn get(x: Float) -> Float\n}\n"
        "component Sum provides calc: Calc {\n  provide calc {\n"
        "    fn get(x) { return " + _interleave("x", ["/", "*"] * 120, ["2.0"] * 240) + " }\n"
        "  }\n}\n")
    text = backend_emitter("python").emit(compile_source(src, "provide_3403.rvl"))
    compile(text, "provide_3403.py", "exec")
    assert _bracket_depth(text) < 40


def test_emit_does_not_change_the_caller_s_ir():
    import copy
    src = "fn chain(x: Float) -> Float = " + _interleave("x", ["/", "*"] * 20, ["2.0"] * 40) + "\n"
    ir = compile_source(src, "ir_3403.rvl")
    before = copy.deepcopy(ir)
    backend_emitter("python").emit(ir)
    assert ir == before


def test_a_failed_assert_on_a_long_sum_still_names_both_sides():
    """`assert <long sum> == n` binds each operand to say what it was; a chain
    must not hide the comparison from that."""
    src = ("fn check(x: Int) -> Int {\n  assert x" + " + 1" * 30 + " == 40\n  return x\n}\n")
    text = backend_emitter("python").emit(compile_source(src, "assert_3403.rvl"))
    namespace: dict = {}
    exec(compile(text, "assert_3403.py", "exec"), namespace)
    namespace["check"](10)
    with pytest.raises(AssertionError) as failed:
        namespace["check"](0)
    assert "30" in str(failed.value) and "40" in str(failed.value)


def test_a_widened_chain_is_converted_as_a_whole():
    """The right operand of a mixed equality carries the Int -> Float marker on
    the head of the sum; the whole flat chain is what gets converted."""
    text, got = _run("Bool", "a: Int, x: Float", "x == " + " + ".join(["a"] * 40), 2, 80.0)
    assert got is True
    assert "float(" in text

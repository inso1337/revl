"""Issue #4261: an arithmetic node over a bitwise expression keeps its
`operands: "Int32"` mark in the self-host IR.

Bitwise operators are Int32-only (item 366, docs/arithmetic.md), and the
reference's `_binop_type` answers `Int32` for them in the annotation
projection — the checker refuses a known non-Int32 operand before lowering
(both gates draw the same T1), and the projection itself never raises. The
self-host `binop_ty` answered "", so every rule that reads the inferred type
diverged: the outer `+` over `(a & b)` saw an unknown operand and lost its
`operands` mark (the 32-bit bound the tiers key on), and the equality-widen,
argument-marker, join and return-widen rules diverged the same way.

Each document below is lowered both ways and the IR compared in full: the
reference `compile_source` against the native `lower_to_ir_at`, with the
reference's `manifest` key dropped — an environment artifact of the file set
that the single-document producer never emits (these documents declare no
components, so it carries no source-derived fact). The filename is handed to
both sides so an assert step's `file` key matches.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402
from test_selfhost_compile import _exec_selfhost  # noqa: E402


@pytest.fixture(scope="module")
def native_lower():
    return _exec_selfhost("selfhost/lower.rvl")


def _reference_ir(source: str) -> str:
    ir = compile_source(source, "t.rvl")
    ir.pop("manifest", None)
    return json.dumps(ir, sort_keys=True)


def _native_ir(native_lower, source: str) -> str:
    return json.dumps(json.loads(native_lower["lower_to_ir_at"](source, "t.rvl")),
                      sort_keys=True)


# Each case carries the needle that proves the reference IR exercises what the
# issue is about, so the equality below can fail for the reason the issue
# names. Cases without a needle are parity controls: they read the inferred
# type of a bitwise node through a rule that already agreed.
CASES = {
    # the issue's table rows
    "row_plain": ('fn f(a: Int32, b: Int32) -> Int32 { return a + b }\n', None),
    "row_and_add": ('fn f(a: Int32, b: Int32) -> Int32 { return (a & b) + b }\n',
                    '"operands": "Int32"'),
    "row_shl_sub": ('fn f(a: Int32, b: Int32) -> Int32 { return (a << b) - b }\n',
                    '"operands": "Int32"'),
    "row_shr_add": ('fn f(a: Int32, b: Int32) -> Int32 { return (a >> b) + b }\n',
                    '"operands": "Int32"'),
    "row_or_mul": ('fn f(a: Int32, b: Int32) -> Int32 { return (a | b) * b }\n',
                   '"operands": "Int32"'),
    "row_xor_sub": ('fn f(a: Int32, b: Int32) -> Int32 { return (a ^ b) - b }\n',
                    '"operands": "Int32"'),
    "row_rev_add": ('fn f(a: Int32, b: Int32) -> Int32 { return b + (a & b) }\n',
                    '"operands": "Int32"'),
    # nested, as the issue asks
    "nested": ('fn f(a: Int32, b: Int32) -> Int32 { return ((a & b) + b) * a }\n',
               '"operands": "Int32"'),
    # the other rules that read the inferred type of a bitwise node
    "eq_widen_float": (('fn f(a: Int32, b: Int32, c: Float) -> Bool '
                        '{ return (a & b) == c }\n'), '"widen": "Float"'),
    "eq_widen_int": (('fn f(a: Int32, b: Int32, c: Int) -> Bool '
                      '{ return (a & b) == c }\n'), '"widen": "Int"'),
    "arg_marker": (('fn g(x: Int) -> Int { return x }\n'
                    'fn f(a: Int32, b: Int32) -> Int { return g(a & b) }\n'),
                   '"widen": "Int"'),
    "if_join": (('fn f(a: Int32, b: Int32, c: Bool) -> Int32 '
                 '{ return if (c) { a & b } else { b } }\n'), None),
    "let_bind": (('fn f(a: Int32, b: Int32) -> Int32 { let n = a & b\n'
                  '  return n + b }\n'), '"operands": "Int32"'),
    "un_tilde": ('fn f(a: Int32, b: Int32) -> Int32 { return (~a) + b }\n', None),
    "match_arm": (('fn f(a: Int32, b: Int32, o: Opt[Int32]) -> Int32 '
                   '{ return match o { Some(v) => (a & b) + v, None => b } }\n'),
                  '"operands": "Int32"'),
    "test_body": (('fn f(a: Int32, b: Int32) -> Int32 { return a + b }\n'
                   'test "t" {\n'
                   '  let x: Int32 = 5.to_int32()\n'
                   '  let y: Int32 = 3.to_int32()\n'
                   '  assert ((x & y) + y) == 4\n'
                   '}\n'), '"operands": "Int32"'),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_bitwise_operand_keeps_the_int32_mark(native_lower, name):
    source, needle = CASES[name]
    reference = _reference_ir(source)
    if needle is not None:
        # non-vacuity: the reference really carries the mark this issue is
        # about, so the comparison below can fail for the reason the issue
        # names
        assert needle in reference
    assert _native_ir(native_lower, source) == reference


def test_bitwise_node_itself_carries_no_operands_mark(native_lower):
    """The mark belongs to the arithmetic node, not the bitwise one: the
    reference stamps no `operands` on the `&` node itself, and the native IR
    must not either."""
    source, _ = CASES["row_and_add"]
    reference = json.loads(_reference_ir(source))
    native = json.loads(_native_ir(native_lower, source))

    def bins(ir):
        found = []

        def walk(node):
            if isinstance(node, dict):
                if node.get("kind") == "bin":
                    found.append((node.get("op"), node.get("operands")))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(ir)
        return sorted(found)

    assert bins(reference) == [("&", None), ("+", "Int32")]
    assert bins(native) == bins(reference)


TIER_SUBDIR = {"py": "python", "rust": "rust", "ts": "typescript"}


def _load_reference_emit(tier: str):
    spec = importlib.util.spec_from_file_location(
        "ref_emit_" + tier + "_4261", ROOT / "backends" / TIER_SUBDIR[tier] / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.emit


@pytest.fixture(scope="module")
def native_driver():
    return _exec_selfhost("selfhost/compile.rvl")


@pytest.fixture(scope="module")
def reference_emit():
    return {tier: _load_reference_emit(tier) for tier in TIER_SUBDIR}


EMIT_CASES = {
    "and_add": CASES["row_and_add"][0],
    "nested": CASES["nested"][0],
}


@pytest.mark.parametrize("tier", ("py", "ts", "rust"))
@pytest.mark.parametrize("name", sorted(EMIT_CASES))
def test_emitted_bytes_keep_the_32_bit_bound(native_driver, reference_emit,
                                             tier, name):
    """End to end: the mark reaches the tier output, so the emitted arithmetic
    carries the 32-bit bound the reference emits, on every tier that reads
    `operands`."""
    source = EMIT_CASES[name]
    want = reference_emit[tier](compile_source(source, "t.rvl"))
    got = native_driver["compile_to"](source, tier)
    assert got == want

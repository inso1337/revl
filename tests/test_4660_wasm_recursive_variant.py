"""Issue #4660: the reference WASM emitter crashed (RecursionError) on a
recursive variant type the frontend admits.

`_check_type` (backends/wasm/emit.py) recursed into a tagged union's payload
types with no cycle guard, so `type Tree = Leaf | Node(Tree)` — and mutually
recursive variants — recursed until Python's recursion limit: a raw
`RecursionError` on frontend-admitted input, surfacing through
`gate.compile_to(src, "wasm")` as a `COMPILER_FAULT` verdict. Per the
project's refusal taxonomy (src/revl/refusal.py, issue #1406) an emitter
fault on admitted input must become a named `EmitError` tier refusal (or be
lowered), never a raw traceback.

This tier renders a tagged payload in a single slot and cannot box a
recursive one (the rust tier boxes recursive payloads, issues #919/#2328,
and the other reference tiers emit them clean), so the fix is the named
refusal: `_check_type` now threads a visited set through its recursion and
raises an `EmitError` naming the recursive type. Recursive RECORD fields are
unaffected — the record arm only inspects function-typed fields, and the
rest of a record's surface is checked where the field is read, so the
control program still emits.

The self-hosted wasm port (selfhost/emit_wasm.rvl's `type_refusal`) had the
same unguarded recursion and crashed identically; it now threads the same
visited set and answers with its standing convention — the
`<<UNSUPPORTED-TYPE:...>>` marker naming the recursive type — instead of
crashing.

Checked here:
  * the reference raises a named `EmitError` (not `RecursionError`) on a
    directly recursive variant and on mutually recursive variants — on the
    base emitter both crash with `RecursionError`;
  * `gate.compile_to(src, "wasm")` returns a `TIER_REFUSED` verdict naming
    the recursion, where the base returned `COMPILER_FAULT`;
  * controls: a recursive record field and a plain variant still emit clean;
  * the self-hosted port emits the `<<UNSUPPORTED-TYPE:Tree>>` marker for
    the recursive type (direct and mutual) instead of crashing, and still
    emits a plain variant without any marker.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_source  # noqa: E402
from revl.gate import FAULT, TIER_REFUSED, compile_to  # noqa: E402

RECURSIVE_VARIANT = '''type Tree = Leaf | Node(Tree)
fn is_leaf(t: Tree) -> Bool {
  return match t { Leaf => true, _ => false }
}
'''

MUTUAL_VARIANTS = '''type A = X(B) | Y
type B = Z(A) | W
fn f(a: A) -> Int { return 1 }
'''

RECURSIVE_RECORD = '''type Node = { next: Opt[Node], v: Int }
fn f(n: Node) -> Int { return n.v }
'''

PLAIN_VARIANT = '''type Shape = Circle | Square
fn area(s: Shape) -> Int { return 1 }
'''


def _load_wasm_emit():
    spec = importlib.util.spec_from_file_location(
        "wasmemit_reference_4660", ROOT / "backends" / "wasm" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ir(src: str) -> dict:
    return compile_source(src, "wasm_recursive_variant.rvl")


def test_reference_refuses_recursive_variant_by_name():
    wasm = _load_wasm_emit()
    with pytest.raises(wasm.EmitError) as excinfo:
        wasm.emit(_ir(RECURSIVE_VARIANT))
    assert "recursive" in str(excinfo.value)
    assert "Tree" in str(excinfo.value)


def test_reference_refuses_mutual_recursion_by_name():
    wasm = _load_wasm_emit()
    with pytest.raises(wasm.EmitError) as excinfo:
        wasm.emit(_ir(MUTUAL_VARIANTS))
    assert "recursive" in str(excinfo.value)


def test_gate_verdict_is_a_tier_refusal_not_a_compiler_fault():
    outcome = compile_to(RECURSIVE_VARIANT, "wasm")
    assert not outcome.verdict.admitted
    assert outcome.verdict.code == TIER_REFUSED
    assert outcome.verdict.code != FAULT
    assert "recursive" in (outcome.verdict.message or "")


def test_recursive_record_field_still_emits():
    wasm = _load_wasm_emit()
    out = wasm.emit(_ir(RECURSIVE_RECORD))
    assert out


def test_plain_variant_still_emits():
    wasm = _load_wasm_emit()
    out = wasm.emit(_ir(PLAIN_VARIANT))
    assert out
    assert "UNSUPPORTED" not in out


def test_selfhost_port_marks_the_recursive_type_instead_of_crashing():
    sys.path.insert(0, str(ROOT / "tests"))
    import test_selfhost_emit_wasm as G

    emitted = G._exec_emitted()
    out = emitted["emit_wasm_src"](_ir(RECURSIVE_VARIANT))
    assert "<<UNSUPPORTED-TYPE:Tree>>" in out
    mutual = emitted["emit_wasm_src"](_ir(MUTUAL_VARIANTS))
    assert "<<UNSUPPORTED-TYPE:" in mutual


def test_selfhost_port_still_emits_a_plain_variant_clean():
    sys.path.insert(0, str(ROOT / "tests"))
    import test_selfhost_emit_wasm as G

    emitted = G._exec_emitted()
    out = emitted["emit_wasm_src"](_ir(PLAIN_VARIANT))
    assert "UNSUPPORTED" not in out

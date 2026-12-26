"""Issue #4661: the reference WASM emitter crashed (KeyError) when an
expression read an effect bind.

The v3 expression renderer's `var` arm (backends/wasm/emit.py's `_expr`)
guarded `scope.slots` but read `scope.types[name]` unguarded. An effect bind
enters `scope.slots` when its bracket renders (`scope[bind] = "(global.get
…)"`) but never enters `scope.types` on this tier, so ANY read of an effect
bind — an undo referencing its own bind (the issue's repro), an undo reading
an earlier bind, a later acquisition reading the bind — crashed with a raw
`KeyError` on frontend-admitted input, surfacing through
`gate.compile_to(src, "wasm")` as a `COMPILER_FAULT` verdict. The other five
reference tiers emit these programs cleanly.

Per the refusal taxonomy (src/revl/refusal.py, issue #1406) the fault becomes
a named `EmitError` tier refusal: the `var` arm now guards `scope.types` with
the same membership check the type-inference path already used, and raises an
`EmitError` naming the bind. Reading an effect bind is not lowerable on this
tier at all (every read shape crashed before this change, so no passing
document is affected); the hosted tiers emit them.

The self-hosted wasm port never had this crash — its `var` arm reads through
`map_get`, which defaults missing keys, and it answers the component with its
standing `<<UNSUPPORTED-COMPONENT:...>>` marker — so no port change is owed
and the reference edit is line-neutral (+9/−9: the guard is offset by
compressing three comment blocks in the same `_expr`), which keeps the
ratchet's reference-twin rule from firing.

Checked here:
  * the issue's repro (undo referencing its own bind) raises a named
    `EmitError`, where the base crashed with `KeyError: 'n'`;
  * the broader class mapped while investigating — an undo reading an
    earlier bind and a later acquisition reading the bind — refuses by name
    too, where the base crashed;
  * `gate.compile_to(src, "wasm")` returns `TIER_REFUSED`, where the base
    returned `COMPILER_FAULT`;
  * controls: an undo that does not read the bind and a constant undo still
    emit, and the self-hosted port's marker answer is unchanged.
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

HEAD = '''type Note = { tag: Str, size: Int }
fn note_for(k: Int) -> Note { return { tag: "n", size: k } }
fn drop_note(n: Note) -> Int { return n.size }
fn use_note(n: Note) -> Int { return n.size + 1 }
'''

#: the issue's reproducer: the undo references the bind being defined
SELF_REF_UNDO = HEAD + '''component C {
  let n = effect note_for(3) undo drop_note(n)
}
'''

#: an undo reading an EARLIER effect bind (mapped while investigating:
#: the crash class is any effect-bind read, not only the self-reference)
EARLIER_BIND_UNDO = HEAD + '''component C {
  let a = effect note_for(1) undo drop_note(note_for(0))
  let b = effect note_for(2) undo drop_note(a)
}
'''

#: a later acquisition reading the bind
LATER_ACQUIRE_READS = HEAD + '''component C {
  let n = effect note_for(3) undo drop_note(note_for(0))
  let m = effect use_note(n) undo drop_note(note_for(0))
}
'''

#: controls: undos that read no effect bind
UNDO_WITHOUT_BIND = HEAD + '''component C {
  let n = effect note_for(3) undo drop_note(note_for(0))
}
'''

CONSTANT_UNDO = HEAD + '''component C {
  let n = effect note_for(3) undo drop_note({ tag: "x", size: 0 })
}
'''


def _load_wasm_emit():
    spec = importlib.util.spec_from_file_location(
        "wasmemit_reference_4661", ROOT / "backends" / "wasm" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ir(src: str) -> dict:
    return compile_source(src, "wasm_effect_bind_read.rvl")


def test_reference_refuses_self_referential_undo_by_name():
    wasm = _load_wasm_emit()
    with pytest.raises(wasm.EmitError) as excinfo:
        wasm.emit(_ir(SELF_REF_UNDO))
    assert "typeless" in str(excinfo.value)
    assert "`n`" in str(excinfo.value)


def test_reference_refuses_earlier_bind_read_by_name():
    wasm = _load_wasm_emit()
    with pytest.raises(wasm.EmitError) as excinfo:
        wasm.emit(_ir(EARLIER_BIND_UNDO))
    assert "typeless" in str(excinfo.value)


def test_reference_refuses_later_acquire_read_by_name():
    wasm = _load_wasm_emit()
    with pytest.raises(wasm.EmitError) as excinfo:
        wasm.emit(_ir(LATER_ACQUIRE_READS))
    assert "typeless" in str(excinfo.value)


def test_gate_verdict_is_a_tier_refusal_not_a_compiler_fault():
    outcome = compile_to(SELF_REF_UNDO, "wasm")
    assert not outcome.verdict.admitted
    assert outcome.verdict.code == TIER_REFUSED
    assert outcome.verdict.code != FAULT
    assert "typeless" in (outcome.verdict.message or "")


def test_undo_without_bind_read_still_emits():
    wasm = _load_wasm_emit()
    out = wasm.emit(_ir(UNDO_WITHOUT_BIND))
    assert out


def test_constant_undo_still_emits():
    wasm = _load_wasm_emit()
    out = wasm.emit(_ir(CONSTANT_UNDO))
    assert out


def test_selfhost_port_marker_answer_is_unchanged():
    sys.path.insert(0, str(ROOT / "tests"))
    import test_selfhost_emit_wasm as G

    emitted = G._exec_emitted()
    out = emitted["emit_wasm_src"](_ir(SELF_REF_UNDO))
    assert "<<UNSUPPORTED-COMPONENT:C>>" in out

"""Issue #4260: the self-host py emitter fired a deferred emission at once in
value positions, and dropped an emission extern's DECLARED compensate at a
provide-method emit site — both silent, neither marked.

Gap 1 (byte-exact fix): a call to a `deferred` emission extern is ENQUEUED
wherever its `emit` marker appears — a step, the tail `= emit d(..)`, a
`let`/`assign`/`return` value (reference issue #1457: "the step above and every
value position render the same text"). The reference makes the check in its
shared expression renderer; the port now makes it in `method_value`, before
`is_value_emission` would fire the call at once. `ok_emit_tail.rvl` and the
tail/let/assign/return positions below are byte-identical to the reference
emitter. Positions the frontend refuses anyway (an unmarked call, a function
value, an arrow or `await` in a method body, any `emit` in a module `fn` body)
are pinned by tests/test_gate_deferred_reach_1688.py and were probe-checked
here to refuse identically on both sides.

Gap 2 (loud refusal, the issue's allowed alternative): an emission extern that
DECLARES its own `compensate`, emitted from a provide-method site with no
site-spelled clause, owes a registration the reference makes
(`_method_compensated_fire`, item 254 / #1592). Porting that registration
byte-exact needs the reference's `_method_compensation` / `_named_call_kwarg` /
`_inverse_expr` machinery — a dedicated change — so the port now marks the form
`<<UNSUPPORTED-METHODSTEP:extern-declared-compensate>>` (emit_py.rvl::method_step)
and the driver refuses it before emitting (compile.rvl::method_compensate_refusal
walks the IR for method emit steps AND value positions; dropped_shape_marker
recognizes the emitter's marker as a backstop for direct emit_py_src callers),
instead of emitting a program that fires with nothing to offset it. Computer-use
externs are excluded: their `declared_crossing` decoration registers the
compensation itself, as the reference's `_method_compensated_extern` excludes
them too. Deferred emissions are excluded: they enqueue on both sides. The ts
port already renders the form byte-identically, and its driver output is
pinned unchanged here.

Both repository documents are pinned: `ok_emit_tail.rvl` joined the
`tests/test_selfhost_emit_py.py` CORPUS sweep (byte-exact, with the
statement-position `ok_emit_step.rvl`), and `extern_compensate.rvl` is pinned
here as a refusal — its py output is now a marked refusal, not reference
bytes, so it cannot join the byte-comparison corpus by construction. The
let/assign/return value positions are pinned inline below with the same
oracle the corpus test uses; they are not separate corpus documents because
each would need its own extern declaration with an inline host body, which
the host-line ratchet counts against the floor.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_files, compile_source  # noqa: E402
from test_selfhost_compile import _exec_selfhost  # noqa: E402


def _load_reference_emit(subdir: str, name: str):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "backends" / subdir / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def emitted():
    return _exec_selfhost("selfhost/emit_py.rvl")


@pytest.fixture(scope="module")
def driver():
    return _exec_selfhost("selfhost/compile.rvl")


@pytest.fixture(scope="module")
def reference_py():
    return _load_reference_emit("python", "pyemit_reference_4260")


@pytest.fixture(scope="module")
def reference_ts():
    return _load_reference_emit("typescript", "tsemit_reference_4260")


OK_EMIT_TAIL = "tests/fixtures/deferred_reach/ok_emit_tail.rvl"
EXTERN_COMPENSATE = "tests/fixtures/emit_ts_corpus/extern_compensate.rvl"


def test_ok_emit_tail_is_byte_identical(emitted, reference_py):
    """The issue's first document: the tail `= emit deliver(..)` now enqueues,
    byte-for-byte the reference's line."""
    ir = compile_files([str(ROOT / OK_EMIT_TAIL)])
    want = reference_py.emit(ir)
    got = emitted["emit_py_src"](ir)
    assert got == want
    assert "_revl_frame.enqueue_deferred('deliver'" in got


HEAD = '''extern emission deferred fn deliver(sink: Str, msg: Str) = @py { return }
service Ops { emission fn enqueue(sink: Str, msg: Str) }
component Agent provides ops: Ops {
  provide ops {
'''
TAIL = '''  }
}
'''

#: the #1457 positions, each a provide-method body over the same deferred extern
POSITIONS = {
    "statement": '''    fn enqueue(sink, msg) {
      emit deliver(sink, msg)
    }
''',
    "tail": '''    fn enqueue(sink, msg) = emit deliver(sink, msg)
''',
    "let_value": '''    fn enqueue(sink, msg) {
      let r = emit deliver(sink, msg)
      return 1
    }
''',
    "assign_value": '''    fn enqueue(sink, msg) {
      var v = sink
      v = emit deliver(sink, msg)
      return v
    }
''',
    "return_value": '''    fn enqueue(sink, msg) {
      return emit deliver(sink, msg)
    }
''',
}


@pytest.mark.parametrize("name", sorted(POSITIONS))
def test_deferred_enqueue_in_every_value_position(emitted, reference_py, name):
    """Each position renders the reference's enqueue line, byte-for-byte."""
    src = HEAD + POSITIONS[name] + TAIL
    ir = compile_source(src, "x.rvl")
    want = reference_py.emit(ir)
    got = emitted["emit_py_src"](ir)
    assert got == want
    assert "_revl_frame.enqueue_deferred('deliver'" in got


def test_extern_declared_compensate_is_marked(emitted):
    """The issue's second document: the provide-method emit site now carries
    the UNSUPPORTED marker instead of silently dropping the declared
    compensation."""
    ir = compile_files([str(ROOT / EXTERN_COMPENSATE)])
    got = emitted["emit_py_src"](ir)
    assert "<<UNSUPPORTED-METHODSTEP:extern-declared-compensate>>" in got


def test_driver_refuses_the_marked_form(driver):
    """The driver refuses the marked form instead of handing back a program
    that fires with nothing to offset it; the wire names the component and the
    extern whose declared compensation would be dropped."""
    src = (ROOT / EXTERN_COMPENSATE).read_text(encoding="utf-8")
    got = driver["compile_to_at"](src, "py", str(ROOT / EXTERN_COMPENSATE))
    assert got.startswith(
        "REFUSED|UNSUPPORTED|component `Book`: a provide-method emission of extern `put_row`, "
        "which declares its own `compensate`, is not supported by the self-host py emitter"
    ), got[:200]


def test_driver_emits_ok_emit_tail_byte_identical(driver, reference_py):
    """End to end through the driver: the tail document's py output equals the
    reference emitter's bytes."""
    path = ROOT / OK_EMIT_TAIL
    src = path.read_text(encoding="utf-8")
    ir = compile_files([str(path)])
    want = reference_py.emit(ir)
    got = driver["compile_to_at"](src, "py", str(path))
    assert got == want


def test_ts_driver_output_unchanged(driver, reference_ts):
    """Control: the ts port already renders the declared compensate
    byte-identically, and the driver must not refuse its output — the marker
    recognition is output-based, and ts output carries no marker."""
    path = ROOT / EXTERN_COMPENSATE
    src = path.read_text(encoding="utf-8")
    ir = compile_files([str(path)])
    want = reference_ts.emit(ir)
    got = driver["compile_to_at"](src, "ts", str(path))
    assert got == want

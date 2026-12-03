"""issue #3830 (wasm tier): functional record update `{r | f = e}` emits on wasm.

A wasm record is a flat array of 8-byte slots in linear memory (one per field,
in declaration order), so the update lowers to a fresh `$alloc` block, a
`memory.copy` of the base into it, and an `i64.store`/`i32.store` of each
updated field at its declared offset:

    (call $alloc (i32.const 24))
    (local.set $__revl_tmp)
    (memory.copy (local.get $__revl_tmp) (local.get $p_p) (i32.const 24))
    (i64.store (local.get $__revl_tmp) ... )   ;; the updated field

A fresh value, the base untouched, every update expression evaluated in order
against the same base (docs/records.md §2/§6). `backends/wasm/emit.py`
(`_record_update_expr`) and `selfhost/emit_wasm.rvl` (`render_record_update`,
with `expr_max_depth` treating the update like a record for scratch naming)
emit the same bytes; the corpus document
tests/fixtures/emit_wasm_corpus/record_update.rvl is byte-compared by the CORPUS
sweep in test_selfhost_emit_wasm.py.

No wasm runtime is installed in every sandbox, so there is no execute half
here; the spelling and byte-agreement are pinned, and the layout matches the
literal's slot order, which the tier's corpus already executes elsewhere.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tools", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files  # noqa: E402
from revl.placement import backend_emit_module  # noqa: E402

CORPUS = ROOT / "tests" / "fixtures" / "emit_wasm_corpus" / "record_update.rvl"


def _ref_text(ir) -> str:
    out = backend_emit_module("wasm").emit(ir)
    return "\n".join(out.values()) if isinstance(out, dict) else str(out)


def test_reference_spells_the_memory_copy_clone(tmp_path):
    src = tmp_path / "m.rvl"
    src.write_text(CORPUS.read_text(encoding="utf-8"), encoding="utf-8")
    text = _ref_text(compile_files([str(src)]))
    assert "(call $alloc (i32.const 24))" in text
    assert "(memory.copy (local.get $__revl_tmp) (local.get $p_p) (i32.const 24))" in text
    # updated fields store at their declared offsets (x=0, tag=2)
    assert "(i64.store (local.get $__revl_tmp)" in text
    assert "(i32.add (local.get $__revl_tmp) (i32.const 16))" in text


def test_selfhost_emitter_is_byte_identical():
    import test_selfhost_emit_wasm as T
    ir = compile_files([str(CORPUS)])
    want0 = T._load_reference_emit().emit(ir)
    want = "\n".join(want0.values()) if isinstance(want0, dict) else want0
    got = T._exec_emitted()["emit_wasm_src"](ir)
    assert got == want

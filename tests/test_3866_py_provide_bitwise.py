"""Issue #3866: the py tier's component renderer refused the Int32 bitwise
operators that the module `fn` renderer emits.

`backends/python/emit.py` has two expression renderers: the module-level `_expr`
and `_ComponentEmitter._expr` for provide-method bodies. The component renderer
handled only `!` and `-` in its `un` arm and none of `& | ^ >> <<` in its `bin`
arm, so `~x` (and the bitwise binary ops) in a `provide` method raised
"unsupported unary/binary operator" while the same expression in a module `fn`
emitted fine (the corpus fixture `emit_go_corpus/comp_provide_pure.rvl` stopped
at `Scorer.mask` for exactly this reason).

Both arms now render exactly as the module-level renderer does (Int32 semantics
from item 366 / docs/arithmetic.md: `~x == -x - 1` needs no re-wrap; `&`/`|`/`^`
stay in i32 range for in-range operands; `>>` takes the count mod 32; `<<`
re-wraps through `_revl_i32_wrap`, whose preamble gate `_scan_uses` already
covers component bodies). The self-host emitter's component renderer (`cun` /
`cbin` in selfhost/emit_py.rvl) got the same arms, so the byte-agreement tests
still hold.

Checked here:
  * a provide method using `~x`, `^`, `&`, `|`, `>>`, `<<` emits on py (it
    raised before) and renders BYTE-IDENTICAL to the same expression in a
    module `fn`;
  * the emitted module executes: the fn twin returns the python-computed
    bitwise value, and `<<` wraps into 32-bit two's complement;
  * `_revl_i32_wrap` is emitted when ONLY a provide method uses `<<`;
  * `!` and `-` in a provide method are unchanged.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "backends" / "python"))

from revl import compile_files  # noqa: E402

import runtime as real_runtime  # noqa: E402

COMPONENT = """\
service Scorer {
  fn mask(x: Int32, y: Int32) -> Int32
  fn shl(x: Int32) -> Int32
}

component C provides scorer: Scorer {
  provide scorer {
    fn mask(x: Int32, y: Int32) -> Int32 {
      return ~x ^ y & x | (x >> y)
    }
    fn shl(x: Int32) -> Int32 {
      let three: Int32 = 3.to_int32()
      return x << three
    }
  }
}

fn fn_mask(x: Int32, y: Int32) -> Int32 {
  return ~x ^ y & x | (x >> y)
}

fn fn_shl(x: Int32) -> Int32 {
  let three: Int32 = 3.to_int32()
  return x << three
}
"""

#: `<<` used ONLY inside the provide method - the wrap helper must still be
#: emitted (the `_scan_uses` gate covers component bodies).
COMPONENT_ONLY_SHL = """\
service Scorer {
  fn shl(x: Int32) -> Int32
}

component C provides scorer: Scorer {
  provide scorer {
    fn shl(x: Int32) -> Int32 {
      let three: Int32 = 3.to_int32()
      return x << three
    }
  }
}
"""


def _emit(tmp_path: Path, source: str, name: str = "m.rvl") -> str:
    main = tmp_path / name
    main.write_text(source, encoding="utf-8")
    ir = compile_files([str(main)])
    spec = importlib.util.spec_from_file_location(
        "pyemit_3866", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.emit(ir)


def _exec(code: str) -> dict:
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = real_runtime
    try:
        ns = {}
        exec(compile(code, "m.py", "exec"), ns)
    finally:
        if previous is not None:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return ns


def _return_lines(code: str, marker: str) -> list[str]:
    return [l.strip() for l in code.splitlines()
            if l.strip().startswith("return") and marker in l]


def test_provide_method_emits_bitwise_ops_and_matches_the_fn_renderer(tmp_path):
    code = _emit(tmp_path, COMPONENT)
    provide_lines = _return_lines(code, "(~x)")
    fn_lines = _return_lines(code, "fn_mask")  # fn body line has no marker; use (~x)
    # both renderers produced the SAME bitwise line
    assert _return_lines(code, "(~x)") == [
        "return (((~x) ^ (y & x)) | (x >> (y & 31)))",
    ] * 2, "provide and fn bodies must render byte-identical"
    assert "return _revl_i32_wrap(x << (three & 31))" in code
    assert fn_lines == []  # sanity: the fn def line itself carries no marker


def test_emitted_module_executes_with_the_fn_twin(tmp_path):
    code = _emit(tmp_path, COMPONENT)
    ns = _exec(code)
    assert ns["fn_mask"](5, 2) == ((~5) ^ (2 & 5) | (5 >> 2))
    # `<<` wraps into 32-bit two's complement
    wrapped = (2**30 << 3) & 0xFFFFFFFF
    wrapped = wrapped - 0x100000000 if wrapped & 0x80000000 else wrapped
    assert ns["fn_shl"](2**30) == wrapped


def test_wrap_helper_emitted_when_only_a_provide_method_uses_shl(tmp_path):
    code = _emit(tmp_path, COMPONENT_ONLY_SHL, name="m2.rvl")
    assert "def _revl_i32_wrap" in code
    assert "return _revl_i32_wrap(x << (three & 31))" in code


def test_unary_not_and_minus_in_a_provide_method_are_unchanged(tmp_path):
    src = """\
service P {
  fn f(x: Int32, b: Bool) -> Int32
}

component C provides p: P {
  provide p {
    fn f(x: Int32, b: Bool) -> Int32 {
      if (!b) { return -x }
      return x
    }
  }
}
"""
    code = _emit(tmp_path, src, name="m3.rvl")
    assert "(not b)" in code
    assert "(-x)" in code or "_revl_i32(-x)" in code

"""Issue #3844: record update on a generic record instance was refused by the
checker on every tier.

```revl
type Box[T] = { v: T, n: Int }
fn bump(b: Box[Int]) -> Box[Int] { return { b | n = b.n + 1 } }
```

refused with "record update requires a record type, `Box[Int]` is not one":
`typecheck.py`'s record-update arm looked the WHOLE applied type name up in the
type table (`types.get(base_t)`), which is keyed by the record NAME, so an
applied generic never resolved.

The arm now uses `nominal_record_fields(base_t, types)`, which looks the HEAD up
and substitutes the type arguments into the declared field types - so a
`Box[Int]` base is checked exactly like the non-generic case, and a wrong field
type is refused naming the SUBSTITUTED type ("expects `Int`, got `Str`").

A second, pre-existing py bug this exposed: `_emit_types` emitted
`class Box: v: T` for a generic record, and Python evaluates class-body
annotations at class-definition time, so ANY module declaring a generic record
failed to load with `NameError: name 'T' is not defined`. The annotation is now
quoted (`v: 'T'`) when it mentions one of the record's own type parameters, same
as forward refs. The self-host emitter's `type_ann` got the same quoting.

Checked here:
  * the issue's repro compiles, emits on py/ts, and RUNS (update spreads the
    base dict, replaced field updated);
  * wrong field type refused with the substituted type; unknown field refused
    naming `Box[Int]`; non-record base and wrong arity still refused;
  * a generic record's module LOADS on py (the quoted annotation) and a
    non-generic record's annotations are unchanged (unquoted);
  * rust/go/java/wasm still refuse the record update at EMIT - a pre-existing
    per-tier gap tracked by #3830, not by this checker fix (the checker is
    shared, so the admission is the same on every tier).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "backends" / "python"))

from revl import RevlError, compile_files  # noqa: E402
from revl.compiler import compile_source  # noqa: E402
from revl.placement import backend_emit_module  # noqa: E402

import runtime as real_runtime  # noqa: E402

BOX = """\
type Box[T] = { v: T, n: Int }

fn bump(b: Box[Int]) -> Box[Int] {
  return { b | n = b.n + 1 }
}

fn revalue(b: Box[Int]) -> Box[Int] {
  return { b | v = 42 }
}
"""


def _emit_py(tmp_path: Path, source: str, name: str = "m.rvl") -> str:
    main = tmp_path / name
    main.write_text(source, encoding="utf-8")
    ir = compile_files([str(main)])
    spec = importlib.util.spec_from_file_location(
        "pyemit_3844", ROOT / "backends" / "python" / "emit.py")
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


def test_issue_repro_compiles_emits_and_runs(tmp_path):
    code = _emit_py(tmp_path, BOX)
    ns = _exec(code)
    assert ns["bump"]({"v": 1, "n": 1}) == {"v": 1, "n": 2}
    assert ns["revalue"]({"v": 1, "n": 1}) == {"v": 42, "n": 1}
    # the update lowers to a spread, on the py tier and the ts tier alike
    assert "{**b, 'n':" in code
    ir_spec = compile_files  # keep the linter quiet about the import above
    main = tmp_path / "m.rvl"
    ir = compile_files([str(main)])
    ts = backend_emit_module("typescript").emit(ir)
    ts = "\n".join(ts.values()) if isinstance(ts, dict) else str(ts)
    assert "...b" in ts


def test_wrong_field_type_is_refused_with_the_substituted_type():
    src = ('type Box[T] = { v: T, n: Int }\n'
           'fn f(b: Box[Int]) -> Box[Int] { return { b | v = "str" } }\n')
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "m.rvl")
    msg = excinfo.value.message
    assert "`v`" in msg and "`Int`" in msg and "`Str`" in msg


def test_unknown_field_is_refused_naming_the_applied_type():
    src = ('type Box[T] = { v: T, n: Int }\n'
           'fn f(b: Box[Int]) -> Box[Int] { return { b | z = 1 } }\n')
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "m.rvl")
    assert "`z`" in excinfo.value.message
    assert "Box[Int]" in excinfo.value.message


def test_non_record_base_and_wrong_arity_are_still_refused():
    with pytest.raises(RevlError) as e1:
        compile_source(
            "fn f(xs: List[Int]) -> List[Int] { return { xs | length = 1 } }\n",
            "m.rvl")
    assert "requires a record type" in e1.value.message
    with pytest.raises(RevlError) as e2:
        compile_source(
            "type Box[T] = { v: T }\n"
            "fn f(b: Box[Int, Str]) -> Box[Int, Str] { return { b | v = 1 } }\n",
            "m.rvl")
    assert "type argument" in e2.value.message


def test_generic_record_module_loads_on_py(tmp_path):
    """`class Box: v: T` raised NameError at module load; the param annotation
    is now quoted."""
    code = _emit_py(tmp_path, BOX + "\nfn zero() -> Int { return 0 }\n")
    assert "v: 'T'" in code
    ns = _exec(code)  # must not raise NameError
    assert ns["zero"]() == 0


def test_non_generic_record_annotations_are_unchanged(tmp_path):
    src = ("type Server = { host: Str, port: Int }\n"
           "fn f(s: Server) -> Server { return { s | port = 1 } }\n")
    code = _emit_py(tmp_path, src, name="s.rvl")
    assert "host: str" in code and "port: int" in code
    assert "'T'" not in code
    ns = _exec(code)
    assert ns["f"]({"host": "x", "port": 8080}) == {"host": "x", "port": 1}


def test_other_tiers_refuse_the_update_at_emit_not_at_check(tmp_path):
    """The checker is shared, so the admission is identical on every tier;
    rust/go/java/wasm refuse the record update at EMIT (issue #3830's gap),
    and the program still compiles (the checker admits it)."""
    main = tmp_path / "m.rvl"
    main.write_text(BOX, encoding="utf-8")
    ir = compile_files([str(main)])
    for tier in ("rust", "java", "go", "wasm"):
        with pytest.raises(Exception) as excinfo:
            backend_emit_module(tier).emit(ir)
        assert "record update" in str(excinfo.value) or "not lowerable" in str(excinfo.value)

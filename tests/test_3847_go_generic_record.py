"""issue #3847: a generic record type emitted Go that does not build.

`type Box[T] = { v: T, n: Int }` lowered to `type Box struct { V T ... }` (the
type parameter `T` printed verbatim into the struct field, where Go sees an
undefined type) and a `-> Box[Int]` return printed as the surface spelling
`Box[Int]`, which Go parses as an index expression on an undefined `Box`, not
a type. The composite literal `Box{V: x, N: 1}` named the bare struct, so even
had the declaration parsed, `wrap` would not have type-checked against it.

The fix mirrors the generic VARIANT path (issue #2471) for records:

* `_emit_v3_go_types` declares `type Box[T any] struct { V T; N int64 }` when
  the spec carries `params`;
* `_go_v3_type` / `_go_type` render an applied generic record as its Go
  instantiation (`Box[Int]` -> `Box[int64]`, nested `Box[Box[Int]]` ->
  `Box[Box[int64]]`), and a bare head as the `any` instantiation
  (`_v3_generic_record`, the record twin of `_v3_generic_variant`);
* a record literal whose flow target is an applied generic record spells the
  instantiation in the composite literal (`Box[int64]{V: x, N: 1}`); with no
  target the type parameters are bound from the field values' inferred types
  (`{ v: x, n: 1 }` with `x: Int` binds `T` to `Int`), an unbound parameter
  staying `any`.

Every emitted package here is `go build`-ed when a Go toolchain is present
(the same contract as tests/test_go_carried_set_builds.py), and the
non-generic record declaration is pinned byte-for-byte so the generic arm
cannot bleed into the plain path.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files  # noqa: E402
from revl.placement import backend_emit_module  # noqa: E402

GO_BIN = shutil.which("go") or (
    "/usr/local/go/bin/go" if Path("/usr/local/go/bin/go").exists() else None)


def _emit_go(source: str, tmp_path: Path) -> str:
    src = tmp_path / "m.rvl"
    src.write_text(source, encoding="utf-8")
    ir = compile_files([str(src)])
    out = backend_emit_module("go").emit(ir)
    return "\n".join(out.values()) if isinstance(out, dict) else str(out)


def _go_build(emitted: str, tmp_path: Path) -> None:
    if GO_BIN is None:
        pytest.skip("no Go toolchain on PATH")
    mod = tmp_path / "mod"
    mod.mkdir(exist_ok=True)
    (mod / "go.mod").write_text("module emitted\n\ngo 1.25\n", encoding="utf-8")
    body = emitted.replace("package emitted", "package main", 1)
    (mod / "emitted.go").write_text(body, encoding="utf-8")
    (mod / "main.go").write_text(
        "package main\n\nfunc main() { _ = wrap(41) }\n", encoding="utf-8")
    proc = subprocess.run([GO_BIN, "build", "./..."], cwd=mod,
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, f"go build failed:\n{proc.stderr}\n{emitted}"


PROGRAM = """type Box[T] = { v: T, n: Int }
type Pair = { a: Int, b: Int }

fn wrap(x: Int) -> Box[Int] { return { v: x, n: 1 } }
fn unwrap(b: Box[Int]) -> Int { return b.v }
fn nest(x: Int) -> Box[Box[Int]] { return { v: { v: x, n: 2 }, n: 3 } }
fn first(xs: List[Box[Int]]) -> Int { return xs[0].v }
fn mk_pair(a: Int, b: Int) -> Pair { return { a: a, b: b } }
fn boxed_pair(p: Pair) -> Box[Pair] { return { v: p, n: 9 } }
"""


def test_generic_record_declares_a_go_generic_struct(tmp_path):
    out = _emit_go(PROGRAM, tmp_path)
    assert "type Box[T any] struct {" in out
    assert "\tV T `json:\"v\"`" in out
    assert "\tN int64 `json:\"n\"`" in out


def test_applied_generic_record_renders_the_instantiation(tmp_path):
    out = _emit_go(PROGRAM, tmp_path)
    assert "func wrap(x int64) Box[int64] {" in out
    assert "return Box[int64]{V: x, N: 1}" in out
    assert "func unwrap(b Box[int64]) int64 {" in out
    assert "func nest(x int64) Box[Box[int64]] {" in out
    assert "return Box[Box[int64]]{V: Box[int64]{V: x, N: 2}, N: 3}" in out
    assert "func first(xs []Box[int64]) int64 {" in out
    assert "func boxed_pair(p Pair) Box[Pair] {" in out
    assert "return Box[Pair]{V: p, N: 9}" in out
    # the old broken spellings must be gone
    assert "Box[Int]" not in out
    assert "\tV T " in out  # the declaration keeps the parameter; uses do not
    assert "func wrap(x int64) Box[" in out and "Box[Int]" not in out


def test_non_generic_record_is_byte_identical(tmp_path):
    out = _emit_go(PROGRAM, tmp_path)
    assert "type Pair struct {" in out
    assert "type Pair[" not in out
    assert "return Pair{A: a, B: b}" in out


def test_bare_generic_record_head_is_the_any_instantiation(tmp_path):
    from backends.go import emit as go_emit
    types = {"Box": {"params": ["T"], "kind": "record",
                     "fields": {"v": "T", "n": "Int"}}}
    assert go_emit._go_v3_type("Box[Int]", types) == "Box[int64]"
    assert go_emit._go_v3_type("Box[Str]", types) == "Box[string]"
    assert go_emit._go_v3_type("Box", types) == "Box[any]"
    assert go_emit._go_v3_type("Box[Box[Int]]", types) == "Box[Box[int64]]"
    # a non-generic record head is untouched
    types["Pair"] = {"kind": "record", "fields": {"a": "Int"}}
    assert go_emit._go_v3_type("Pair", types) == "Pair"
    # variants still route through their own helper
    assert go_emit._v3_generic_record("Mb[Int]", {"Mb": {
        "params": ["T"], "kind": "variant", "cases": []}}) is None


def test_emitted_package_builds_with_go(tmp_path):
    out = _emit_go(PROGRAM, tmp_path)
    _go_build(out, tmp_path)


def test_minimal_repro_builds_with_go(tmp_path):
    out = _emit_go(
        "type Box[T] = { v: T, n: Int }\n\n"
        "fn wrap(x: Int) -> Box[Int] { return { v: x, n: 1 } }\n", tmp_path)
    assert "type Box[T any] struct {" in out
    assert "func wrap(x int64) Box[int64] {" in out
    assert "return Box[int64]{V: x, N: 1}" in out
    _go_build(out, tmp_path)


# The issue's program with a `test` block that reads the fields back: the
# reference and the self-host emitter agree byte-for-byte, and `go test` runs
# the block, so a field typed by the parameter (`b.v` on a `Box[Int]`) compares
# as the instantiated type, not as an untyped `T`.
RUNTIME = """type Box[T] = { v: T, n: Int }

fn wrap(x: Int) -> Box[Int] { return { v: x, n: 1 } }

fn label(s: Str) -> Box[Str] { return { v: s, n: 2 } }

fn total(b: Box[Int]) -> Int { return b.v + b.n }

test "a generic record round-trips" {
  let b = wrap(41)
  assert b.v == 41
  assert total(b) == 42
  assert label("x").v == "x"
  assert label("x").n == 2
}
"""


# A typed local and an untyped local of a generic record name the instantiation
# (a bare head is no target), and a record whose fields carry the parameter
# inside other types (`List[T]`, `Box[T]`, `Opt[T]`) substitutes it there too;
# a record update on a typed generic local is typed by its instantiation.
LOCALS = """type Box[T] = { v: T, n: Int }
type Bag[T] = { xs: List[T], b: Box[T], o: Opt[T] }

fn mk(x: Int) -> Bag[Int] { return { xs: [x], b: { v: x, n: 0 }, o: Some(x) } }

fn typed_local() -> Int {
  let x: Box[Int] = { v: 1, n: 1 }
  return x.v + 1
}

fn inferred_local() -> Int {
  let b = { v: 41, n: 1 }
  return b.v + 1
}

fn updated() -> Int {
  let x: Box[Int] = { v: 1, n: 1 }
  let y = {x | v = 7}
  return y.v
}

test "typed and inferred locals" {
  assert typed_local() == 2
  assert updated() == 7
  assert inferred_local() == 42
  let g = mk(3)
  assert g.b.v == 3
  assert g.b.n == 0
}
"""

_CASES = {
    "issue_program": (RUNTIME, ["type Box[T any] struct {"]),
    "locals_and_nested_fields": (LOCALS, [
        "x := Box[int64]{V: 1, N: 1}", "b := Box[int64]{V: 41, N: 1}", "return revlAdd(b.V, 1)",
        "y := func() Box[int64] { _r := x; _r.V = 7; return _r }()",
        "Xs: []int64{x}, B: Box[int64]{V: x, N: 0}, O: RevlOpt[int64]{"]),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_program_agrees_and_runs_on_go(tmp_path, case):
    if GO_BIN is None:
        pytest.skip("no Go toolchain on PATH")
    sys.path.insert(0, str(ROOT / "tests"))
    import test_selfhost_emit_go as sh
    from revl import compile_source
    source, present = _CASES[case]
    ir = compile_source(source)
    want = sh._load_reference_emit().emit(ir)
    assert sh._exec_emitted()["emit_go_src"](ir) == want
    for text in present:
        assert text in want, text
    assert "Box[Int]" not in want and "Box[any]" not in want
    assert "[]T{" not in want and "Box[T]{" not in want
    path = tmp_path / "emitted_test.go"
    path.write_text(want, encoding="utf-8")
    proc = subprocess.run(
        [GO_BIN, "test", str(path)], capture_output=True, text=True,
        env={**os.environ, "GO111MODULE": "off"}, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr

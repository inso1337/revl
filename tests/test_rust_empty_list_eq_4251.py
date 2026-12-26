"""Issue #4251: `xs == []` failed `cargo build` on the rust tier for List[Str],
List[Float] and nested lists, and refused with a wrong-way message on wasm.

The checker accepts the comparison (the empty literal types as `List[Never]`,
bottom, compatible with every list), but no tier could render the literal:
rust emitted a bare `vec![]` and rustc could not infer the element type where
more than one `PartialEq` impl applies (E0283), and wasm died in `_list_type`
with "an untyped empty list literal needs an expected List type" — a message
about the literal that points away from the real limit, which is that list
equality is not lowerable on that tier at all (the annotated form `xs == n`
already refuses with the equality message).

The fix is emitter-local on both tiers, exactly where the issue points:

- rust (`_binop`, the equality arm): when one operand is an empty list
  literal, render it as `Vec::<T>::new()` with the element type the OTHER
  operand carries (`_v3_infer_type`). Conservative: an un-inferable other
  side, a `List[Never]` one, or `[] == []` stays byte-identical to before.
- wasm (`_bin_expr`): an empty list literal in an equality refuses with the
  same "equality on this tier is lowerable for ..." message the annotated
  form gets, instead of the untyped-literal message.

These tests stay outside `tests/fixtures/emit_rust_corpus/` on purpose, same
as test_emit_rust_keyword_field_4045.py: the corpus is cross-checked
byte-for-byte against the self-hosted emitter (tests/test_selfhost_emit_rust.py),
which does not carry either fix yet, so a corpus document would turn the
sweep red until the self-host mirror lands.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402


def _load_emitter(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_rust():
    return _load_emitter("rsemit_4251", "backends/rust/emit.py")


def _load_wasm():
    return _load_emitter("wasmemit_4251", "backends/wasm/emit.py")


EQUALITY_DOC = """
fn e(xs: List[Str]) -> Int { if (xs == []) { return 1 }
 return 0 }

fn f(xs: List[Float]) -> Int { if ([] == xs) { return 1 }
 return 0 }

fn g(xs: List[List[Int]]) -> Int { if (xs == []) { return 1 }
 return 0 }

fn h(xs: List[Int]) -> Int { if (xs != []) { return 1 }
 return 0 }

test "t" {
  assert e([]) == 1
  assert e(["a"]) == 0
  assert f([]) == 1
  assert f([1.5]) == 0
  assert g([]) == 1
  assert g([[1]]) == 0
  assert h([]) == 0
  assert h([1]) == 1
}
"""

BOTH_EMPTY_DOC = """
fn z() -> Bool { return [] == [] }
"""


def _write(tmp_path: Path, source: str) -> Path:
    path = tmp_path / "prog.rvl"
    path.write_text(source, encoding="utf-8")
    return path


def _emit_rust(tmp_path: Path, source: str) -> str:
    return _load_rust().emit(compile_files([str(_write(tmp_path, source))]))


def test_empty_list_literal_takes_the_other_operands_element_type(tmp_path):
    src = _emit_rust(tmp_path, EQUALITY_DOC)
    assert "xs == Vec::<String>::new()" in src
    assert "Vec::<f64>::new() == xs" in src
    assert "xs == Vec::<Vec<i64>>::new()" in src
    assert "xs != Vec::<i64>::new()" in src
    # no bare untyped empty vec is left in a comparison
    assert "== vec![]" not in src
    assert "!= vec![]" not in src
    assert "vec![] ==" not in src


def test_both_empty_stays_untyped(tmp_path):
    """`[] == []` has no other operand to take a type from: byte-identical."""
    src = _emit_rust(tmp_path, BOTH_EMPTY_DOC)
    assert "vec![] == vec![]" in src
    assert "Vec::<" not in src


def test_wasm_refuses_with_the_equality_message(tmp_path):
    wasm = _load_wasm()
    with pytest.raises(wasm.EmitError) as exc:
        wasm.emit(compile_files([str(_write(tmp_path, EQUALITY_DOC))]))
    assert "equality on this tier is lowerable for Int, Int32, Bool, Float, and Str" \
        in str(exc.value)
    assert "untyped empty list literal" not in str(exc.value)


def test_wasm_both_empty_keeps_the_old_message(tmp_path):
    wasm = _load_wasm()
    with pytest.raises(wasm.EmitError) as exc:
        wasm.emit(compile_files([str(_write(tmp_path, BOTH_EMPTY_DOC))]))
    assert "an untyped empty list literal needs an expected List type" \
        in str(exc.value)


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
def test_empty_list_equality_crate_builds_and_runs(tmp_path):
    """End-to-end: the emitted crate must `cargo test` green — on main the
    List[Str]/List[Float]/nested comparisons were E0283 build failures."""
    reference = _load_rust()
    src = reference.emit(compile_files([str(_write(tmp_path, EQUALITY_DOC))]))
    crate = tmp_path / "crate"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(reference.cargo_toml("revl_eq4251"),
                                      encoding="utf-8")
    (crate / "src" / "lib.rs").write_text(src, encoding="utf-8")
    result = subprocess.run(["cargo", "test"], cwd=crate,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test result: ok" in result.stdout
    assert "1 passed" in result.stdout

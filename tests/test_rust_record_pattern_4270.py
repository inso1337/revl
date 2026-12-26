"""Issue #4270: two record-destructuring forms the compiler accepts and py
runs gave rust that cargo refuses.

1. A pattern naming a proper subset of the record's fields emitted
   `let R { a } = r;` — rust E0027 ("pattern does not mention field `b`").
2. A `var` pattern emitted `let mut R { a, b } = r;` — refused ("`mut` must
   be attached to each individual binding").

`_v3_let_pattern`'s record arm now appends `..` when the resolved record
declares fields the pattern leaves out (`_V3Ctx.record_fields_for` maps the
emitted type name back to the declared fields), and puts `mut` on each
binding of a `var` pattern instead of on the `let`. A pattern naming every
field, not mutable, emits byte-identically to before, and an unresolvable
record type keeps the old spelling (no `..` is guessed).

These tests stay outside `tests/fixtures/emit_rust_corpus/` on purpose, same
as test_emit_rust_keyword_field_4045.py and
test_rust_empty_list_eq_4251.py: the corpus is cross-checked byte-for-byte
against the self-hosted emitter (tests/test_selfhost_emit_rust.py), which
does not carry this fix yet (the issue asks for the self-host mirror too),
so a corpus document would turn the sweep red until that mirror lands.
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


def _load_reference_emit():
    spec = importlib.util.spec_from_file_location(
        "rsemit_4270", ROOT / "backends" / "rust" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: Both forms together, inside a loop, a match arm and a lambda (an arrow is
#: expression-bodied, so the destructuring sits in the match expression its
#: body yields), plus the full-pattern control that must not change.
MATRIX = """
type R = { a: Int, b: Int }
type Pick = First | Second

fn partial(r: R) -> Int { let { a } = r return a }

fn mutable(r: R) -> Int { var { a, b } = r a = a + b return a }

fn both(r: R) -> Int { var { a } = r a = a + 1 return a }

fn full(r: R) -> Int { let { a, b } = r return a + b }

fn in_loop(rs: List[R]) -> Int {
  var total = 0
  for (r of rs) {
    let { a } = r
    total = total + a
  }
  return total
}

fn in_match(r: R, p: Pick) -> Int {
  return match p {
    First => { let { a } = r a },
    Second => { var { a, b } = r a = a + b a },
  }
}

fn in_lambda(r: R, p: Pick) -> Int {
  let g = (x: Int) => match p {
    First => { let { a } = r a + x },
    Second => { var { a, b } = r a = a + b a + x },
  }
  return g(1)
}

test "matrix" {
  assert partial({ a: 1, b: 2 }) == 1
  assert mutable({ a: 1, b: 2 }) == 3
  assert both({ a: 1, b: 2 }) == 2
  assert full({ a: 1, b: 2 }) == 3
  assert in_loop([{ a: 1, b: 2 }, { a: 3, b: 4 }]) == 4
  assert in_match({ a: 1, b: 2 }, First) == 1
  assert in_match({ a: 1, b: 2 }, Second) == 3
  assert in_lambda({ a: 5, b: 6 }, First) == 6
  assert in_lambda({ a: 5, b: 6 }, Second) == 12
}
"""


def _write(tmp_path: Path, source: str) -> Path:
    path = tmp_path / "prog.rvl"
    path.write_text(source, encoding="utf-8")
    return path


def _emit(tmp_path: Path, source: str) -> str:
    return _load_reference_emit().emit(compile_files([str(_write(tmp_path, source))]))


def test_a_subset_pattern_gets_a_rest(tmp_path):
    src = _emit(tmp_path, MATRIX)
    assert "let R { a, .. } = r;" in src


def test_a_var_pattern_puts_mut_on_each_binding(tmp_path):
    src = _emit(tmp_path, MATRIX)
    assert "let R { mut a, mut b } = r;" in src
    assert "let mut R" not in src


def test_a_var_subset_pattern_combines_both(tmp_path):
    src = _emit(tmp_path, MATRIX)
    assert "let R { mut a, .. } = r;" in src


def test_a_full_immutable_pattern_is_byte_identical(tmp_path):
    src = _emit(tmp_path, MATRIX)
    assert "let R { a, b } = r;" in src
    for line in src.splitlines():
        if "let R { a, b }" in line:
            assert ".." not in line and "mut" not in line


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
def test_record_patterns_crate_builds_and_runs(tmp_path):
    """End-to-end: the emitted crate must `cargo test` green — on main the
    subset and `var` forms were E0027 / `mut`-placement build failures."""
    reference = _load_reference_emit()
    src = reference.emit(compile_files([str(_write(tmp_path, MATRIX))]))
    crate = tmp_path / "crate"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(reference.cargo_toml("revl_pat4270"),
                                      encoding="utf-8")
    (crate / "src" / "lib.rs").write_text(src, encoding="utf-8")
    result = subprocess.run(["cargo", "test"], cwd=crate,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test result: ok" in result.stdout
    assert "1 passed" in result.stdout

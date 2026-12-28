"""Issue #4045: a recursive record field whose name is a Rust keyword was
declared `Box<..>` but constructed WITHOUT the `Box::new(..)` wrap, so the
emitted crate failed `cargo build` with E0308 ("expected `Box<Option<Node>>`,
found `Option<_>`").

`_recursive_boxed_edges` keys `boxed_fields` by the RAW `(type, field)` names
("so the declaration site, the constructor, and the record literal all agree
without threading the mangled idents"), and the read site (`_boxed_field_read`)
already looks a field up by its raw name. The record-literal construction site
alone passed the MANGLED field name (`box` -> `box_`) to `ctx.field_is_boxed`,
so the lookup missed exactly when the field name mangle changed it — a Rust
keyword — and the literal emitted `box_: None` against a declared
`box_: Box<Option<Node>>`. Non-keyword recursive fields were unaffected
(mangled == raw), which is why the corpus never caught it.

The fix looks the field up by its source name, like the read site does. These
tests stay outside `tests/fixtures/emit_rust_corpus/` on purpose, same as
test_emit_rust_opt_recursion_919.py: the corpus is cross-checked byte-for-byte
against the self-hosted emitter (tests/test_selfhost_emit_rust.py), whose
construction-side `Box::new(..)` port is the open PR #4042, not main.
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
        "rsemit_kw4045", ROOT / "backends" / "rust" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


KEYWORD_BOX = """
type Node = { label: Str, box: Opt[Node] }

pub fn make() -> Node {
  return { label: "x", box: None }
}

pub fn nest(n: Node) -> Node {
  return { label: "y", box: Some(n) }
}

pub fn label_of(n: Node) -> Str {
  return n.label
}

pub fn inner(n: Node) -> Opt[Node] {
  return n.box
}
"""

# A keyword-named field of a NON-recursive record must stay unboxed: the fix
# widens which lookups hit, not which edges exist.
PLAIN_KEYWORD = """
type Plain = { box: Int, label: Str }

pub fn make_plain() -> Plain {
  return { box: 1, label: "p" }
}

pub fn box_of(p: Plain) -> Int {
  return p.box
}
"""


def _write(tmp_path: Path, source: str) -> Path:
    path = tmp_path / "prog.rvl"
    path.write_text(source, encoding="utf-8")
    return path


def _emit(tmp_path: Path, source: str) -> str:
    return _load_reference_emit().emit(compile_files([str(_write(tmp_path, source))]))


def test_keyword_field_declaration_is_boxed(tmp_path):
    src = _emit(tmp_path, KEYWORD_BOX)
    assert "box_: Box<Option<Node>>" in src


def test_keyword_field_none_literal_is_boxed(tmp_path):
    src = _emit(tmp_path, KEYWORD_BOX)
    assert "box_: Box::new(None)" in src
    assert "box_: None" not in src


def test_keyword_field_some_literal_is_boxed(tmp_path):
    src = _emit(tmp_path, KEYWORD_BOX)
    assert "box_: Box::new(Some(n))" in src


def test_keyword_field_read_unboxes(tmp_path):
    src = _emit(tmp_path, KEYWORD_BOX)
    assert "return (*n.box_);" in src


def test_non_recursive_keyword_field_is_not_boxed(tmp_path):
    src = _emit(tmp_path, PLAIN_KEYWORD)
    assert "box_: i64" in src
    assert "Box::new" not in src


HARNESS = (
    "#[cfg(test)]\n"
    "mod revl_issue4045 {\n"
    "    use super::*;\n"
    "    #[test]\n"
    "    fn keyword_box_field_roundtrips() {\n"
    "        let a = make();\n"
    "        assert_eq!(label_of(a), \"x\");\n"
    "        let b = nest(make());\n"
    "        assert_eq!(label_of(b), \"y\");\n"
    "        let c = nest(make());\n"
    "        assert!(inner(c).is_some());\n"
    "        let d = make();\n"
    "        assert!(inner(d).is_none());\n"
    "    }\n"
    "}\n"
)


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
def test_keyword_field_crate_builds_and_runs(tmp_path):
    """End-to-end: the emitted crate must `cargo test` green — on main the
    literal half of this document was an E0308 build failure."""
    reference = _load_reference_emit()
    src = reference.emit(compile_files([str(_write(tmp_path, KEYWORD_BOX))]))
    crate = tmp_path / "crate"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(reference.cargo_toml("revl_kw4045"),
                                      encoding="utf-8")
    (crate / "src" / "lib.rs").write_text(src + "\n" + HARNESS, encoding="utf-8")
    result = subprocess.run(["cargo", "test"], cwd=crate,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test result: ok" in result.stdout
    assert "keyword_box_field_roundtrips" in result.stdout

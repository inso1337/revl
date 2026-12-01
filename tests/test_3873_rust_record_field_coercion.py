"""issue #3873: the self-host rust emitter gives record field values the same
care as the reference.

`backends/rust/emit.py` passes every record field value of a literal (and of a
record update) through the per-field rule: by-value clone, the `Any` coercion
(`Value::new(serde_json::Value::from(..))`, with the checked `from_f64` form
for Float and the array rebuild for `List[Any]`) when the declared field type
erases to `Value` and is not one of the record's own type parameters, and the
`Box::new(..)` wrap when the boxing pass put the field behind a `Box`
(recursive struct-field edge, E0072). `selfhost/emit_rust_core.rvl` did neither
in `render_record` nor `render_record_update`, so the two emitters diverged on
exactly those fields (and could fail to build).

The corpus document `tests/fixtures/emit_rust_corpus/record_field_coercion.rvl`
exercises all of it — an `Any` field filled from Int/Str/Float literals in a
literal AND in an update, and a recursive `Opt[Node]` field boxed in both —
and is byte-compared against the reference by the CORPUS sweep in
test_selfhost_emit_rust.py. Here it is pinned explicitly and built+run under
cargo from BOTH emitters' output.

Also ported with this issue: the reference reduces the derive set of any item
that CONTAINS the erased `Value` (`Clone, Debug` only, no serde) — the corpus
document's `Envelope` is the first to need it, so
`selfhost/emit_rust.rvl`'s `emit_v3_types` now computes the same
value-carrying set (`value_carrying_types` in the core) and applies it to
records and variants alike.
"""

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tools", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files  # noqa: E402
from test_selfhost_emit_rust import (  # noqa: E402
    CORPUS_DIR, _exec_emitted, _load_bench_rust, _load_reference_emit)

FIXTURE = CORPUS_DIR / "record_field_coercion.rvl"


@pytest.fixture(scope="module")
def emitted():
    return _exec_emitted()


@pytest.fixture(scope="module")
def reference():
    return _load_reference_emit()


def test_fixture_is_byte_identical_between_emitters(emitted, reference):
    ir = compile_files([str(FIXTURE)])
    assert emitted["emit_rust_src"](ir) == reference.emit(ir)


def test_reference_spellings(emitted):
    src = emitted["emit_rust_src"](compile_files([str(FIXTURE)]))
    # the recursive field is Box-wrapped in a literal AND in an update
    assert "next: Box<Option<Node>>," in src
    assert "return Node { val: v, next: Box::new(Some(n)) };" in src
    assert "return Node { next: Box::new(Some(m)), ..n };" in src
    # the Any field coerces concrete scalars, in a literal AND in an update
    assert "payload: Value::new(serde_json::Value::from(41i64))" in src
    assert 'payload: Value::new(serde_json::Value::from(String::from("text")))' in src
    assert "serde_json::Number::from_f64(1.5f64)" in src
    assert "return Envelope { payload: Value::new(serde_json::Value::from(7i64)), ..e };" in src
    # an item carrying the erased Value derives only Clone, Debug
    assert "#[derive(Clone, Debug)]" in src
    assert "pub struct Envelope {" in src


MAIN = r"""
fn main() {
    let n = wrap(String::from("a"), leaf(String::from("b")));
    assert_eq!(n.val, "a");
    let n2 = retag(n.clone(), String::from("c"));
    assert_eq!(n2.val, "c");
    assert_eq!(n2.next.clone().unwrap().val, "b");
    let n3 = rehead(n2.clone(), leaf(String::from("d")));
    assert_eq!(n3.next.unwrap().val, "d");
    let e = int_payload();
    assert_eq!(e.name, "i");
    let e2 = bump_payload(e);
    let _ = e2.payload.clone();
    let _ = str_payload();
    let _ = float_payload();
    let env = envelope(String::from("x"), Value::new(serde_json::Value::from(9i64)));
    assert_eq!(env.name, "x");
    println!("ok");
}
"""


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed")
@pytest.mark.parametrize("backend", ["reference", "selfhost"])
def test_fixture_builds_and_runs_under_cargo(emitted, reference, tmp_path, backend):
    ir = compile_files([str(FIXTURE)])
    src = (reference.emit(ir) if backend == "reference"
           else emitted["emit_rust_src"](ir))
    bench = _load_bench_rust()
    reason = bench.rust_runtime_reason()
    if reason is not None:
        pytest.skip(f"cordis-rs runtime does not resolve here: {reason}")
    (tmp_path / "src").mkdir()
    (tmp_path / "Cargo.toml").write_text(
        reference.cargo_toml("revl_record_field_coercion"), encoding="utf-8")
    (tmp_path / "src" / "main.rs").write_text(src + MAIN, encoding="utf-8")
    result = bench._cargo("run", tmp_path, "--quiet")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok" in result.stdout

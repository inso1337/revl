"""A `pub` function lends its read-only parameters through a wrapper (issue #2907).

A `pub` function used to be exempt from the borrow analysis, so its `List` and
`Str` parameters stayed owned and every caller inside the program copied the
whole value. It now keeps the owned signature on a thin wrapper and moves its
body to a borrowing internal function, which every call in the program goes
to. A `pub` function with nothing to lend is emitted as one function, as
before. The self-host port follows byte for byte
(tests/test_selfhost_emit_rust.py, `pub_borrow_wrapper.rvl`), and that file's
cargo build-and-run test calls the wrappers from hand-written Rust on both
emitters.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent
ROOT = BACKEND.parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_files, compile_source  # noqa: E402

sys.path.insert(0, str(BACKEND))
import test_emit_rust as rust_tests  # noqa: E402

_spec = importlib.util.spec_from_file_location("revl_rust_emit_2907", BACKEND / "emit.py")
emit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(emit)

DOC = ROOT / "tests" / "fixtures" / "emit_rust_corpus" / "pub_borrow_wrapper.rvl"


@pytest.fixture(scope="module")
def rust() -> str:
    return emit.emit(compile_files([str(DOC)]))


def _body(rust: str, name: str) -> str:
    return rust.split(f"fn {name}(")[1].split("\n}")[0]


def test_a_pub_fn_taking_a_list_gets_a_wrapper_and_a_borrowing_fn(rust):
    assert ("pub fn wrap_count_from(ts: Vec<String>, i: i64) -> i64 {\n"
            "    revl_wrap_count_from_borrowed(&ts, i)\n"
            "}\n") in rust, rust
    assert "\nfn revl_wrap_count_from_borrowed(ts: &[String], i: i64) -> i64 {" in rust
    assert "pub fn revl_wrap_count_from_borrowed" not in rust


def test_a_read_only_str_param_is_lent_the_same_way(rust):
    assert ("pub fn wrap_text_len(s: String) -> i64 {\n"
            "    revl_wrap_text_len_borrowed(&s)\n"
            "}\n") in rust, rust
    assert "\nfn revl_wrap_text_len_borrowed(s: &str) -> i64 {" in rust


def test_callers_inside_the_program_call_the_borrowing_fn(rust):
    inner = _body(rust, "revl_wrap_count_from_borrowed")
    # the recursive call threads the slice, with no copy
    assert "revl_wrap_count_from_borrowed(ts, " in inner, inner
    assert "ts.clone()" not in inner, inner
    # another `pub` function lends its own borrowed list straight through
    assert ("return revl_wrap_count_from_borrowed(ts, 0i64);"
            in _body(rust, "revl_wrap_count_all_borrowed"))
    # an owned local is lent, not copied
    built = _body(rust, "wrap_count_built")
    assert "revl_wrap_count_from_borrowed(&ts, n)" in built, built
    assert 'revl_wrap_text_len_borrowed("abc")' in built, built
    # nothing in the program calls a wrapper: each is named once, at its
    # own declaration
    for name in ("wrap_count_from", "wrap_text_len", "wrap_size"):
        assert len(re.findall(rf"\b{name}\b", rust)) == 1, name
    # `wrap_count_all` is named once more, as a value (the owned wrapper)
    assert len(re.findall(r"\bwrap_count_all\b", rust)) == 2


def test_a_pub_fn_with_nothing_to_borrow_is_unchanged(rust):
    assert "pub fn wrap_keep(acc: Vec<String>, n: i64) -> Vec<String> {" in rust
    assert "revl_wrap_keep_borrowed" not in rust
    assert "pub fn wrap_count_built(n: i64) -> i64 {" in rust
    assert "revl_wrap_count_built_borrowed" not in rust
    assert "return wrap_keep(acc, " in _body(rust, "wrap_keep")


def test_a_generic_pub_fn_repeats_its_type_parameters_on_the_wrapper(rust):
    assert ("pub fn wrap_size<T: Clone>(xs: Vec<T>) -> i64 {\n"
            "    revl_wrap_size_borrowed(&xs)\n"
            "}\n") in rust, rust
    assert "\nfn revl_wrap_size_borrowed<T: Clone>(xs: &[T]) -> i64 {" in rust


def test_the_analysis_covers_pub_fns_and_names_only_those_with_a_slot():
    doc = compile_files([str(DOC)])
    analyses = emit._V3Analyses(doc["functions"], doc.get("types") or {})
    assert analyses.fn_list_borrow["wrap_count_from"] == frozenset({0})
    assert analyses.fn_borrow["wrap_text_len"] == frozenset({0})
    assert analyses.fn_list_borrow["wrap_keep"] == frozenset()
    assert analyses.fn_pub_inner == {
        "wrap_count_from": "revl_wrap_count_from_borrowed",
        "wrap_count_all": "revl_wrap_count_all_borrowed",
        "wrap_text_len": "revl_wrap_text_len_borrowed",
        "wrap_size": "revl_wrap_size_borrowed",
    }


def test_the_internal_name_cannot_capture_a_user_name():
    # a user value in the `revl_` namespace always gains a trailing `_`, so
    # the internal function's name is the emitter's alone
    src = emit.emit(compile_source(
        "pub fn size(xs: List[Int]) -> Int { return xs.length() }\n"
        "fn revl_size_borrowed(n: Int) -> Int { return n }\n"
        "pub fn both(xs: List[Int]) -> Int {\n"
        "  return size(xs) + revl_size_borrowed(1)\n"
        "}\n"))
    assert "fn revl_size_borrowed(xs: &[i64]) -> i64 {" in src, src
    assert "fn revl_size_borrowed_(n: i64) -> i64 {" in src, src
    assert "revl_size_borrowed(xs)" in src and "revl_size_borrowed_(1i64)" in src


def test_a_pub_fn_passed_as_a_value_is_the_owned_wrapper():
    src = emit.emit(compile_source(
        "pub fn size(xs: List[Int]) -> Int { return xs.length() }\n"
        "fn apply(f: (List[Int]) -> Int, xs: List[Int]) -> Int {\n"
        "  return f(xs)\n"
        "}\n"
        "pub fn run(xs: List[Int]) -> Int { return apply(size, xs) + size(xs) }\n"))
    # `run` hands `xs` on owned, so it has nothing to lend and no wrapper
    run = _body(src, "run")
    # the value keeps the owned signature its parameter type declares; the
    # direct call goes to the borrowing function
    assert "apply(size.clone(), " in run, src
    assert "revl_size_borrowed(&xs)" in run, src
    assert "fn apply(f: impl Fn(Vec<i64>) -> i64, " in src, src


def test_a_test_named_like_a_borrowing_fn_does_not_redefine_it(rust):
    # the borrowing function's name is taken before a `#[test] fn` is named
    assert rust.count("fn revl_wrap_text_len_borrowed(") == 1, rust
    assert "#[test]\nfn revl_wrap_text_len_borrowed_1() {" in rust, rust


def test_a_pub_fn_passed_as_a_value_in_the_fixture_is_the_wrapper(rust):
    # `ts` goes on owned to the callback, so this one has nothing to lend
    assert "return wrap_apply(wrap_count_all, ts);" in _body(rust, "wrap_count_via_value")


# A lifecycle test is named `revl_lifecycle_<slug>`, the same namespace as the
# borrowing function of a `pub fn lifecycle_<x>`.
_LIFECYCLE_RVL = """
service Counter {
  idempotent emission fn bump(by: Int) -> Int
  fn total() -> Int
}

component Tally provides counter: Counter {
  config { start: Int = 0 }
  let cells = effect Map.new() undo cells.drop()
  provide counter {
    fn bump(by) {
      effect cells.insert("n", by) undo cells.remove("n")
      return by
    }
    fn total() = 0
  }
}

test "nothing to check" {
}

pub fn lifecycle_x(s: Str) -> Int { return s.length() }
lifecycle test "x borrowed" {
}
"""


def test_a_lifecycle_test_named_like_a_borrowing_fn_does_not_redefine_it():
    src = emit.emit(compile_source(_LIFECYCLE_RVL))
    assert src.count("fn revl_lifecycle_x_borrowed(") == 1, src
    assert "fn revl_lifecycle_x_borrowed_1() {" in src, src


@rust_tests.needs_cargo
def test_a_lifecycle_test_named_like_a_borrowing_fn_builds_and_runs(tmp_path):
    src = emit.emit(compile_source(_LIFECYCLE_RVL))
    result = rust_tests._cargo_test(tmp_path, src, "")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "revl_lifecycle_x_borrowed_1 ... ok" in result.stdout, result.stdout

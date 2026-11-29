"""`Str.indexOf(needle, from)` (issue #3512, docs/stdlib-2.0.md §indexOf).

The optional second argument is a start offset in code points. The answer is
still a code-point index into the whole text (not into the tail), -1 when the
needle is absent from `from` on. `from` clamps into `[0, length]`: a negative
value starts at 0, a value past the end starts at the end, so an empty needle
answers the clamped offset on every tier (python's own `find` would answer -1
past the end, JS's `indexOf` would not).

The same revl test blocks run on every tier, and every assertion pins an exact
Int, so a pass on two tiers is identical output on both.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files, compile_source  # noqa: E402
from revl.test import (  # noqa: E402
    run_go, run_java, run_py, run_rust, run_ts, run_wasm)

PROGRAM = """\
test "the next occurrence after an offset" {
  let s = "a.b.c"
  assert s.indexOf(".", 2) == 3
  assert s.indexOf(".", 0) == 1
  assert s.indexOf(".", 1) == 1
  assert s.indexOf(".", 3) == 3
  assert s.indexOf(".", 4) == -1
  assert s.indexOf("c", 4) == 4
  assert s.indexOf("b.", 2) == 2
}

test "from clamps into the text" {
  let s = "a.b.c"
  assert s.indexOf(".", -5) == 1
  assert s.indexOf(".", -1) == 1
  assert s.indexOf(".", 5) == -1
  assert s.indexOf(".", 99) == -1
}

test "an empty needle answers the clamped offset" {
  let s = "a.b.c"
  assert s.indexOf("", 2) == 2
  assert s.indexOf("", 5) == 5
  assert s.indexOf("", 99) == 5
  assert s.indexOf("", -3) == 0
  assert "".indexOf("", 4) == 0
}

test "a needle the tail cannot hold is absent" {
  assert "abcabc".indexOf("abc", 1) == 3
  assert "abcabc".indexOf("abc", 4) == -1
  assert "abc".indexOf("abcd", 0) == -1
}

test "the offset and the answer count code points" {
  let u = "é😀é.é"
  assert u.indexOf("é", 0) == 0
  assert u.indexOf("é", 1) == 2
  assert u.indexOf("é", 3) == 4
  assert u.indexOf(".", 2) == 3
  assert u.indexOf("😀", 1) == 1
  assert u.indexOf("😀", 2) == -1
  assert u.indexOf("", 3) == 3
}

test "the one-argument form is unchanged" {
  assert "a.b.c".indexOf(".") == 1
  assert "a.b.c".indexOf("z") == -1
  assert ["a", "b"].indexOf("b") == 1
}

test "a scan walks every occurrence with the offset it was given" {
  let s = "k=1;k=2;k=3"
  var at = s.indexOf("k=", 0)
  var n = 0
  var last = 0
  while (at >= 0) {
    n = n + 1
    last = at
    at = s.indexOf("k=", at + 1)
  }
  assert n == 3
  assert last == 8
}
"""


@pytest.fixture(scope="module")
def ir():
    return compile_source(PROGRAM)


def test_start_offset_needs_a_str_receiver():
    with pytest.raises(RevlError) as excinfo:
        compile_source(
            "fn bad(xs: List[Int]) -> Int { return xs.indexOf(1, 0) }\n")
    assert "only on a Str receiver" in str(excinfo.value)


def test_start_offset_must_be_an_int():
    with pytest.raises(RevlError):
        compile_source(
            'fn bad(s: Str) -> Int { return s.indexOf("a", "b") }\n')


def test_three_arguments_are_refused():
    with pytest.raises(RevlError) as excinfo:
        compile_source('fn bad(s: Str) -> Int { return s.indexOf("a", 0, 1) }\n')
    assert "takes 1" in str(excinfo.value)


def test_start_offset_result_is_int():
    compile_source('fn f(s: Str) -> Int { return s.indexOf("a", 2) + 1 }\n')


def test_start_offset_in_a_component_body():
    # The component-body lowering has its own arity checks (a `provide`
    # method), which admit the same optional second argument.
    compile_source(
        "service Text {\n"
        "  fn findFrom(s: Str, from: Int) -> Int\n"
        "}\n"
        "component Texts provides text: Text {\n"
        "  provide text {\n"
        '    fn findFrom(s, from) = s.indexOf("a", from)\n'
        "  }\n"
        "}\n")


@pytest.mark.parametrize(
    "run", [run_py, run_ts, run_rust, run_go, run_java, run_wasm],
    ids=["py", "ts", "rust", "go", "java", "wasm"])
def test_index_from_on_tier(ir, run):
    verdict, detail = run(ir)
    if verdict == "skip":
        pytest.skip(str(detail))
    assert verdict == "pass", detail


STDLIB_PROGRAM = """\
use "stdlib/str.rvl" { index_of }

test "index_of takes an optional start offset" {
  assert index_of("a.b.c", ".") == 1
  assert index_of("a.b.c", ".", 2) == 3
  assert index_of("a.b.c", ".", 4) == -1
  assert index_of("a.b.c", "", 99) == 5
}
"""


@pytest.mark.parametrize("run", [run_py, run_ts], ids=["py", "ts"])
def test_stdlib_index_of_from(run, tmp_path):
    (tmp_path / "stdlib").mkdir()
    (tmp_path / "stdlib" / "str.rvl").write_text(
        (ROOT / "stdlib" / "str.rvl").read_text(encoding="utf-8"),
        encoding="utf-8")
    main = tmp_path / "main.rvl"
    main.write_text(STDLIB_PROGRAM, encoding="utf-8")
    verdict, detail = run(compile_files([str(main)]))
    if verdict == "skip":
        pytest.skip(str(detail))
    assert verdict == "pass", detail

"""`indexOf(v, from)` and `index_of_from` (issue #3512, docs/stdlib-2.0.md
§indexOf).

`indexOf` takes an optional start index on a Str and on a List receiver. `from`
is a code-point (Str) or element (List) index, clamped into `[0, length]`: a
negative one starts at 0 (JavaScript's count-from-the-end for arrays is not
followed), one past the end starts at the end. The answer indexes the whole
receiver, `-1` when there is no match at or after `from`, and an empty needle
answers the clamped `from`.

The same revl program runs on every tier this machine has, and every assertion
pins an exact Int, so a pass on two tiers is the same answer on both. The
non-ASCII cases catch a tier that counts UTF-16 units or bytes instead of code
points; the List cases catch a tier that only wired the Str receiver.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files, compile_source  # noqa: E402
from revl.lower import _BUILTIN_METHODS  # noqa: E402
from revl.test import RUNNERS  # noqa: E402
from revl.typecheck import _BUILTIN_SIG  # noqa: E402

STDLIB = ROOT / "stdlib" / "str.rvl"
TIERS = ("py", "ts", "go", "rust", "java", "wasm")

PROGRAM = """\
test "indexOf from: the issue's case" {
  let s = "a.b.c"
  assert s.indexOf(".", 2) == 3
  assert s.indexOf(".", 1) == 1
  assert s.indexOf(".", 4) == 0 - 1
  assert s.indexOf(".") == 1
}

test "a negative from clamps to 0" {
  assert "a.b.c".indexOf(".", 0 - 5) == 1
  assert "a.b.c".indexOf("a", 0 - 1) == 0
  assert "a.b.c".indexOf("", 0 - 2) == 0
}

test "a from at or past the end clamps to the length" {
  assert "a.b.c".indexOf("", 9) == 5
  assert "a.b.c".indexOf("", 5) == 5
  assert "a.b.c".indexOf("c", 5) == 0 - 1
  assert "a.b.c".indexOf(".", 9) == 0 - 1
  assert "".indexOf("", 3) == 0
  assert "a.b.c".indexOf("", 2) == 2
}

test "from and the answer count code points" {
  assert "éé.b".indexOf(".", 1) == 2
  assert "éé.b.".indexOf(".", 3) == 4
  assert "éé".indexOf("é", 1) == 1
  assert "日本.語.".indexOf(".", 3) == 4
  assert "a\U0001f600b\U0001f600c".indexOf("\U0001f600", 2) == 3
  assert "a\U0001f600b\U0001f600c".indexOf("c", 1) == 4
  assert "\U0001f600\U0001f600".indexOf("", 9) == 2
}

test "indexOf from on a List" {
  assert [1, 2, 1].indexOf(1, 1) == 2
  assert [1, 2, 1].indexOf(1, 0) == 0
  assert [1, 2, 1].indexOf(1, 0 - 3) == 0
  assert [1, 2, 1].indexOf(1, 3) == 0 - 1
  assert [1, 2, 1].indexOf(2, 9) == 0 - 1
  assert ["a", "b", "a"].indexOf("a", 1) == 2
  assert ["a", "b", "a"].indexOf("b", 2) == 0 - 1
}

test "a scan walks every hit with no slice and no offset arithmetic" {
  let s = "k=1;k=é;k=3"
  var hits = 0
  var sum = 0
  var at = s.indexOf("k=", 0)
  while (at != 0 - 1) {
    hits = hits + 1
    sum = sum * 100 + at
    at = s.indexOf("k=", at + 1)
  }
  assert hits == 3
  assert sum == 408
}
"""

STDLIB_PROGRAM = """\
use "stdlib/str.rvl" { index_of, index_of_from }

test "index_of_from is indexOf with a start index" {
  assert index_of_from("a.b.c", ".", 2) == 3
  assert index_of_from("a.b.c", ".", 0 - 5) == 1
  assert index_of_from("a.b.c", "", 9) == 5
  assert index_of_from("éé.b", ".", 1) == 2
  assert index_of("a.b.c", ".") == 1
}
"""


@pytest.fixture(scope="module")
def ir():
    return compile_source(PROGRAM, "index_of_from_3512.rvl")


@pytest.fixture(scope="module")
def stdlib_ir(tmp_path_factory):
    # `use` resolves relative to the importing file, so the stdlib file sits
    # beside the program.
    d = tmp_path_factory.mktemp("index_of_from_3512")
    (d / "stdlib").mkdir()
    (d / "stdlib" / "str.rvl").write_text(
        STDLIB.read_text(encoding="utf-8"), encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(STDLIB_PROGRAM, encoding="utf-8")
    return compile_files([str(main)])


def _check(tier: str, ir: dict) -> None:
    status, message = RUNNERS[tier](ir)
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier}: {message}"


@pytest.mark.parametrize("tier", TIERS)
def test_index_of_from_on_every_tier(tier: str, ir: dict):
    _check(tier, ir)


# java is absent: the java tier cannot compile a program that `use`s
# stdlib/str.rvl (javac refuses `dedent`'s untyped list loop, the same on the
# base revision). The builtin under it is pinned on java by the test above.
@pytest.mark.parametrize("tier", ("py", "ts", "go", "rust", "wasm"))
def test_stdlib_index_of_from_on_every_tier(tier: str, stdlib_ir: dict):
    _check(tier, stdlib_ir)


def test_index_of_takes_one_or_two_arguments():
    assert _BUILTIN_METHODS["indexOf"] == (1, 2)
    assert _BUILTIN_SIG["indexOf"] == ("sized", ["@member", "Int"], "Int")


def _refusal(src: str) -> str:
    with pytest.raises(RevlError) as info:
        compile_source(src, "refusal_3512.rvl")
    return str(info.value)


def test_three_arguments_are_refused_with_one_or_two():
    msg = _refusal('test "t" {\n  assert "a.b".indexOf(".", 0, 1) == 1\n}\n')
    assert "builtin `indexOf` takes 1 or 2 argument(s), 3 given" in msg


def test_no_argument_is_refused_with_one_or_two():
    msg = _refusal('test "t" {\n  assert "a.b".indexOf() == 1\n}\n')
    assert "takes 1 or 2 argument(s), 0 given" in msg


def test_the_start_index_must_be_an_int():
    msg = _refusal('test "t" {\n  assert "a.b".indexOf(".", "1") == 1\n}\n')
    assert "builtin `indexOf` argument expects `Int`, got `Str`" in msg


def test_a_bytes_receiver_takes_no_start_index():
    msg = _refusal("fn f(b: Bytes) -> Int { return b.indexOf(1, 0) }\n")
    assert "takes a start index only on a Str or List receiver" in msg


def test_other_builtins_keep_their_exact_arity_text():
    msg = _refusal('test "t" {\n  assert "a".slice(0) == "a"\n}\n')
    assert "builtin `slice` takes 2 argument(s), 1 given" in msg


def test_the_mcp_base_surface_shows_the_start_index_as_optional():
    """The `builtin` buffer agents read must advertise only calls that compile:
    the start index is optional on Str and List and absent on Bytes. A
    `service` signature has no default syntax, so a trailing comment says it;
    the buffer must still parse for `Str.indexOf` to resolve."""
    from revl.mcp.stdlib import _head_surface

    optional = "  // a1 is optional, default 0"
    assert ("  fn indexOf(a0: Str, a1: Int) -> Int" + optional
            in _head_surface("Str").splitlines())
    assert ("  fn indexOf(a0: T, a1: Int) -> Int" + optional
            in _head_surface("List").splitlines())
    assert "  fn indexOf(a0: Int) -> Int" in _head_surface("Bytes").splitlines()

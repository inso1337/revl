"""A line starting with `(` is not a call on the previous line's value.

A statement that starts with `(` on a new line used to be parsed as call
arguments on the previous line's last value, so

    let y = 1
    (xs.push(1))

compiled with `y` bound to a call whose callee is the literal `1`. Two
refusals close that:

  * the parser refuses a postfix `(` that starts on a later line than the
    token before it, telling the writer to join the lines or start the line
    as its own statement with a `let`;
  * the checker refuses a call whose callee's type is definitely not a
    function, so a same-line `(1)(2)` is refused too.

Checked here:
  * the issue's exact repro is refused at parse time;
  * the sibling shapes: `var`, a call result, an index result, and a `(`
    after a `)` on a new line are all refused;
  * a grouping `(` at the start of a line (binary-operator continuation,
    call arguments spanning lines) still parses;
  * same-line calls on a literal, a `let`-bound `Int`, a `Str`, a list and
    a record are refused by the checker;
  * calls on function values — a module `fn`, a `let`-bound arrow, an arrow
    applied in place — still compile.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_source  # noqa: E402

ISSUE_REPRO = """\
test "t" {
  let xs: List[Int] = [1]
  let y = 1
  (xs.push(1))
  assert y == 1
}
"""

PARSE_REFUSED = "a `(` at the start of a line is not a call"
CHECK_REFUSED = "which is not a function"


def _refusal(source: str) -> RevlError:
    with pytest.raises(RevlError) as exc:
        compile_source(source, "g.rvl")
    return exc.value


def test_issue_repro_is_refused():
    err = _refusal(ISSUE_REPRO)
    assert PARSE_REFUSED in err.message, err.message
    assert err.line == 4, err.line


def test_var_and_call_result_and_index_variants_are_refused():
    for head in (
        "  var y = 1\n  (xs.push(1))\n",
        "  let y = inc(1)\n  (xs.push(1))\n",
        "  let y = xs[0]\n  (xs.push(1))\n",
        "  let y = inc(1)\n  (2)\n",
    ):
        source = ("fn inc(x: Int) -> Int { return x + 1 }\n"
                  'test "t" {\n  let xs: List[Int] = [1]\n'
                  + head + "  assert true\n}\n")
        err = _refusal(source)
        assert PARSE_REFUSED in err.message, (head, err.message)


def test_grouping_paren_at_line_start_still_parses():
    source = """\
fn inc(x: Int) -> Int { return x + 1 }
test "t" {
  let a = 1 +
    (2)
  let b = inc(
    1)
  let c = inc((1 +
    2))
  assert a == 3
  assert b == 2
  assert c == 4
}
"""
    compile_source(source, "g.rvl")


def test_same_line_call_on_non_function_callees_is_refused():
    for expr in ("(1)(2)", '("a")(1)', "[1](2)", "(1 + 2)(3)",
                 "{ a: 1 }(2)"):
        source = ('test "t" {\n  let y = ' + expr + '\n  assert y == 1\n}\n')
        err = _refusal(source)
        assert CHECK_REFUSED in err.message, (expr, err.message)


def test_call_on_int_binding_is_refused():
    source = """\
test "t" {
  let x = 1
  let y = x(2)
  assert y == 1
}
"""
    err = _refusal(source)
    assert CHECK_REFUSED in err.message, err.message


def test_function_callees_still_compile():
    source = """\
fn inc(x: Int) -> Int { return x + 1 }
test "t" {
  let f = (x: Int) => inc(x)
  let a = f(1)
  let b = inc(2)
  let c = ((x: Int) => x + 1)(3)
  let xs: List[Int] = [1]
  let d = xs.push(2)
  assert a == 2
  assert b == 3
  assert c == 4
  assert d == [1, 2]
}
"""
    compile_source(source, "g.rvl")

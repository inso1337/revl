"""issue #3514: the "cannot reassign" a lifted match arm produces says why.

A block-bodied match arm lowers by lambda-lifting into a synthetic helper fn,
and every outer name the arm reads arrives there as an immutable parameter.
So an arm that assigns an outer `var` fails with "cannot reassign `xs` — it is
`let`", which blames a correct `var`. The message now says the arm is lifted
and the outer name arrives as an immutable parameter, and the hint points at
the helper-fn form that works: return the new value from a named helper and
assign at the call site. The plain `let` reassignment keeps its old message,
and the parser's arm-must-end-in-an-expression refusal is unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from revl import RevlError, compile_source
from revl.diagnostics import classify

ROOT = Path(__file__).resolve().parents[1]

ARM_ASSIGN = """\
type K = A(Int) | B
fn f(k: K) -> Int {
  var xs: List[Int] = []
  match k {
    A(n) => { if (n > 1) { xs = xs.push(n) }; 0 },
    B => { 0 },
  }
  return xs.length()
}
"""

PLAIN_LET = """\
fn g(x: Int) -> Int {
  let y = 1
  y = 2
  return y
}
"""

ARM_STATEMENT_TAIL = """\
type K = A(Int) | B
fn f(k: K) -> Int {
  var xs: List[Int] = []
  match k {
    A(n) => { if (n > 1) { xs = xs.push(n) } },
    B => { },
  }
  return xs.length()
}
"""

ARM_READS_VAR = """\
type K = A(Int) | B
fn f(k: K) -> Int {
  var xs: List[Int] = [1]
  match k {
    A(n) => { xs.length() + n },
    B => { xs.length() },
  }
  return xs.length()
}
"""


def test_arm_assign_names_the_lifted_arm_and_the_helper_form():
    with pytest.raises(RevlError) as exc:
        compile_source(ARM_ASSIGN, filename="arm.rvl")
    message = str(exc.value)
    assert "cannot reassign `xs`" in message
    assert "match block arm is lifted into a helper fn" in message
    assert "immutable parameter" in message
    assert "#3514" in message
    # the hint points at the working form
    assert "fn step(k: K, xs: List[Int]) -> List[Int]" in message
    assert "xs = step(k, xs)" in message
    # still classified as the binding guarantee, so tooling keys on it as before
    assert "cannot reassign" in message
    assert classify(exc.value)["code"] == "G6"


def test_plain_let_reassign_keeps_the_old_message():
    with pytest.raises(RevlError) as exc:
        compile_source(PLAIN_LET, filename="plain.rvl")
    message = str(exc.value)
    assert "cannot reassign `y`" in message
    assert "it is `let` (single-assignment)" in message
    assert "match block arm" not in message
    assert "make it mutable" in message


def test_statement_tail_arm_is_still_refused_by_the_parser():
    with pytest.raises(RevlError) as exc:
        compile_source(ARM_STATEMENT_TAIL, filename="tail.rvl")
    assert "a match block arm must end in an expression" in str(exc.value)


def test_arm_reading_an_outer_var_still_compiles():
    ir = compile_source(ARM_READS_VAR, filename="read.rvl")
    assert ir["ir_version"] == 3

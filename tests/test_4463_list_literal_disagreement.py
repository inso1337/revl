"""Issue #4463: a list literal whose elements disagree was typed by
last-wins or fell to `List[Never]`, and both answers flow into any
`List[T]` — a heterogeneous literal laundered through a `let` into a
declared list type.

`_infer_ast`'s `ExprList` arm folded elements with `join` and, when the
join failed, either reset to the next element's type (last-wins —
`[1, "s", 2]` inferred `List[Int]`) or left `item` None and returned
`List[Never]` (bottom), which `compatible` admits against any `List[T]`.
Direct check positions already refused the same literal (`return [1, "s"]`
-> "element of `List[Int]` expects `Int`, got `Str`"); the hole was infer
position plus let-laundering.

The fix mirrors the `ExprIf` arm directly above it: when two present
element types do not join, raising mode (filename given) raises a
definite-mismatch diagnostic; infer mode keeps its best-effort answer.
`List[Never]` stays reserved for a genuinely empty literal.

Checked here, on the py tier:

* the issue's repro — `let xs = [1, "s"]` returned from a `-> List[Int]`
  fn — is refused with the disagreement diagnostic (it compiled before);
* the last-wins shape `[1, "s", 2]` is refused the same way;
* the direct check position refuses identically before and after (T1) —
  no behaviour change there;
* a genuinely empty literal still compiles against `List[Int]`;
* elements that DO join still compile.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError  # noqa: E402
from revl.compiler import compile_source  # noqa: E402

#: The issue's repro: a heterogeneous literal laundered through a `let`
#: into the declared `List[Int]` return.
LET_LAUNDERED = '''\
fn f() -> List[Int] {
    let xs = [1, "s"]
    return xs
}
'''

#: The last-wins shape: the trailing element used to reset the inferred
#: type to `Int`, hiding the `Str` element.
LAST_WINS = '''\
fn g() -> List[Int] {
    let xs = [1, "s", 2]
    return xs
}
'''

#: The direct check position, already refused before this fix (T1).
DIRECT = '''\
fn h() -> List[Int] {
    return [1, "s"]
}
'''

#: A genuinely empty literal: `List[Never]` stays reserved for this and
#: must keep flowing into `List[Int]`.
EMPTY = '''\
fn e() -> List[Int] {
    let xs = []
    return xs
}
'''

#: Elements that join: homogeneous and nested-homogeneous literals.
JOINING = '''\
fn j() -> List[Int] {
    let xs = [1, 2, 3]
    return xs
}
fn k() -> List[List[Int]] {
    let ys = [[1, 2], [3]]
    return ys
}
'''


def _refusal(src: str, filename: str = "i.rvl") -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, filename)
    return excinfo.value


def test_let_laundered_disagreement_is_refused():
    err = _refusal(LET_LAUNDERED)
    assert "list literal elements disagree" in err.message
    assert "Int" in err.message and "Str" in err.message


def test_last_wins_shape_is_refused():
    err = _refusal(LAST_WINS)
    assert "list literal elements disagree" in err.message


def test_direct_check_position_refusal_is_unchanged():
    err = _refusal(DIRECT)
    assert getattr(err, "code", None) == "T1"
    assert "expects `Int`, got `Str`" in err.message


def test_empty_literal_still_compiles():
    compile_source(EMPTY, "empty.rvl")


def test_joining_elements_still_compile():
    compile_source(JOINING, "joining.rvl")

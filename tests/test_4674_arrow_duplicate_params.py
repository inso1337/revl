"""Issue #4674: an arrow function may not declare the same parameter twice.

The plain-fn path refuses a duplicate parameter ("duplicate parameter `x` in
fn f"); both arrow paths bound the name twice in silence, the second binding
shadowing the first, and the py emitter wrote both names into a `lambda`,
which Python refuses as a syntax error ("duplicate argument"). The checker
now refuses the duplicate in every position an arrow is checked or inferred:
a `let` (annotated or not), a call argument, a `return`, and bare parameters
alike. A call that stands alone as a statement and an arrow whose parameters
are distinct are unaffected.
"""

import pytest

from revl import compile_source
from revl.errors import RevlError


def _refusal(src: str) -> str:
    with pytest.raises(RevlError) as err:
        compile_source(src, "arrow_dup_4674.rvl")
    return err.value.message


DUP_ARROW = "(x: Int, x: Int) => x"


def test_an_annotated_duplicate_is_refused_in_a_let():
    message = _refusal(
        "fn f() -> Int {\n"
        f"  let g = {DUP_ARROW}\n"
        "  return g(1, 2)\n"
        "}\n")
    assert "duplicate parameter `x` in arrow function" in message


def test_a_bare_duplicate_is_refused():
    message = _refusal(
        "fn f() -> Int {\n"
        "  let g = (x, x) => x\n"
        "  return g(1, 2)\n"
        "}\n")
    assert "duplicate parameter `x` in arrow function" in message


def test_a_duplicate_is_refused_in_a_checking_position():
    message = _refusal(
        "fn f() -> Int {\n"
        f"  let g: (Int, Int) -> Int = {DUP_ARROW}\n"
        "  return g(1, 2)\n"
        "}\n")
    assert "duplicate parameter `x` in arrow function" in message


def test_a_duplicate_is_refused_in_argument_position():
    message = _refusal(
        "fn apply(f: (Int, Int) -> Int) -> Int = f(1, 2)\n"
        f"fn g() -> Int = apply({DUP_ARROW})\n")
    assert "duplicate parameter `x` in arrow function" in message


def test_a_duplicate_is_refused_in_return_position():
    message = _refusal(f"fn f() -> (Int, Int) -> Int = {DUP_ARROW}\n")
    assert "duplicate parameter `x` in arrow function" in message


def test_distinct_parameters_still_compile():
    compile_source(
        "fn f() -> Int {\n"
        "  let g = (x: Int, y: Int) => x\n"
        "  return g(1, 2)\n"
        "}\n",
        "arrow_dup_4674.rvl")


def test_a_parameter_may_still_shadow_an_outer_name():
    compile_source(
        "fn f(x: Int) -> Int {\n"
        "  let g = (x: Int) => x\n"
        "  return g(1) + x\n"
        "}\n",
        "arrow_dup_4674.rvl")


def test_the_plain_fn_refusal_is_unchanged():
    message = _refusal("fn f(x: Int, x: Int) -> Int = x\n")
    assert "duplicate parameter `x` in fn f" in message

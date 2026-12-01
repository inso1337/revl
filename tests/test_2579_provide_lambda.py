"""A lambda in a provide-method body types as it does in a `fn` body (#2579).

A stratum-3 arrow carried no type: a `let`-bound arrow was called with any
argument, an arrow passed to a `fn` matched any parameter type, the result of
an arrow applied in place flowed anywhere, and lowering an arrow left its
parameter types in the enclosing scope. Each program below compiled while its
`fn` twin was refused. The lowering now records the function type `infer_ast`
gives the arrow beside its IR node, so the `let`, the call and the parameter
row are held to it through the checks a `fn` body already runs, and the arrow's
parameters are scoped to its body.
"""

import pytest

from revl import compile_source
from revl.errors import RevlError

PRELUDE = """fn apply(f: (Int) -> Int, n: Int) -> Int { return f(n) }
service Jobs { fn run(n: Int) -> Int }
"""


def _method(body: str) -> str:
    return PRELUDE + f"""component C provides jobs: Jobs {{
  provide jobs {{
    fn run(n) {{
{body}
    }}
  }}
}}
"""


def _fn(body: str) -> str:
    return PRELUDE + f"fn twin() -> Int {{\n{body}\n}}\n"


def _refusal(src: str) -> str:
    with pytest.raises(RevlError) as err:
        compile_source(src, "lambda_2579.rvl")
    return err.value.message


CASES = {
    "let-bound arrow called with the wrong argument": (
        _method('      let g = (v: Int): Int => v\n      return g("s")'),
        _fn('  let g = (v: Int): Int => v\n  return g("s")'),
        "argument 1 of `g` expects `Int`, got `Str`",
    ),
    "arrow passed where another function type is expected": (
        _method('      return apply((v: Int): Str => "s", 1)'),
        _fn('  let k = (v: Int): Str => "s"\n  return apply(k, 1)'),
        "argument 1 of `apply(...)` expects `(Int) -> Int`, got `(Int) -> Str`",
    ),
    "result of an arrow applied in place": (
        _method("      let r: Result[Str, Str] = Err(((v: Int): Int => v)(1))\n"
                "      return 1"),
        _fn("  let r: Result[Str, Str] = Err(((v: Int): Int => v)(1))\n"
            "  return 1"),
        "`let r: Result[Str, Str]` expects `Result[Str, Str]`, got `Result[Any, Int]`",
    ),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_provide_method_arrow_is_refused_as_its_fn_twin_is(case):
    method, twin, message = CASES[case]
    assert _refusal(method) == message
    assert _refusal(twin) == message


def test_an_arrow_parameter_does_not_leak_into_the_enclosing_scope():
    # `v` is the `Str` local, not the arrow's `Int` parameter, after the arrow
    without = _method('      let v = "s"\n      return v')
    with_arrow = _method('      let v = "s"\n'
                         '      let g = (w: Int): Int => w\n'
                         '      let h = (v: Int): Int => v\n'
                         '      return v')
    message = "`run` returns expects `Int`, got `Str`"
    assert _refusal(without) == message
    assert _refusal(with_arrow) == message


def test_a_well_typed_arrow_in_a_provide_method_still_compiles():
    compile_source(_method('      let g = (v: Int): Int => v\n'
                           '      let r: Result[Int, Str] = Ok(((v: Int): Int => v)(1))\n'
                           '      let v = "s"\n'
                           '      let h = (v: Int): Int => v\n'
                           '      return apply(g, 1) + apply(w => w + 1, 2)'),
                   "lambda_2579.rvl")

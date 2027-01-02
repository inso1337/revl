"""Finding B (issue #4484): stratum 3 accepted interior numeric widening that
stratum 1 refuses — a parity-contract violation (items 392/404/405).

`check_ast`'s tail follows its `compatible` check with `refuse_nested_widening`,
so a `List[Int]` value returned where a `List[Float]` is declared is refused in
a `fn` body ("the `Int` inside is not widened to `Float` (only a bare value
widens)"). `check_ir`'s tail had only the `compatible` check, which admits the
same flow elementwise — so the identical program compiled inside a
provide-method body and crossed the service boundary with unconverted elements.

`check_ir`'s tail now runs the same type-level probe (`nested_widening`) after
its `compatible` check, spelled out rather than via `refuse_nested_widening`
because IR nodes are not AST constructors (`_site_children` would answer None
and only that bare-value branch would run) and `check_ir` carries its own line
number. Bare-value widening is untouched: `nested_widening` answers None when
the only widening is at the top level, and literal elements are bare values.

Scoped to Finding B only; Finding A (interior widening *marking*) needs the
twinned `lower.py` and stays open.
"""

import pytest

from revl import RevlError, compile_source


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as info:
        compile_source(src, "t.rvl")
    return info.value


def _provide(body: str, returns: str = "List[Float]") -> str:
    return (
        f"service K {{ fn get() -> {returns} }}\n"
        "component C provides k: K {\n"
        "  provide k {\n"
        f"    fn get() = {body}\n"
        "  }\n"
        "}\n"
    )


TYPED_VAR_S3 = (
    "service K { fn get() -> List[Float] }\n"
    "component C provides k: K {\n"
    "  provide k {\n"
    "    fn get() { let xs: List[Int] = [1, 2]; return xs }\n"
    "  }\n"
    "}\n"
)

PARAM_FLOW_S3 = (
    "service K { fn get(xs: List[Int]) -> List[Float] }\n"
    "component C provides k: K {\n"
    "  provide k {\n"
    "    fn get(xs) = xs\n"
    "  }\n"
    "}\n"
)


def test_typed_var_return_refused_in_provide_method():
    err = _refusal(TYPED_VAR_S3)
    assert err.code == "T1"
    assert "expects `List[Float]`, got `List[Int]`" in err.message
    assert "only a bare value widens" in err.message
    assert err.line == 4


def test_param_flow_refused_in_provide_method():
    err = _refusal(PARAM_FLOW_S3)
    assert "expects `List[Float]`, got `List[Int]`" in err.message


def test_stratum1_and_stratum3_agree():
    """The parity contract: the same flow refuses in both strata."""
    fn_body = "fn f() -> List[Float] { let xs: List[Int] = [1, 2]; return xs }\n"
    err1 = _refusal(fn_body)
    err3 = _refusal(TYPED_VAR_S3)
    assert "only a bare value widens" in err1.message
    assert "only a bare value widens" in err3.message


def test_float_elements_still_compile_in_provide_method():
    compile_source(_provide("[1.0, 2.0]"), "t.rvl")


def test_literal_int_elements_still_compile():
    """Literal elements are bare values and widen, in both strata."""
    compile_source(_provide("[1, 2]"), "t.rvl")
    compile_source("fn f() -> List[Float] { return [1, 2] }\n", "t.rvl")


def test_bare_value_widening_untouched():
    """An Int value returned where a Float is declared still widens."""
    compile_source(
        "service K { fn get() -> Float }\n"
        "component C provides k: K {\n"
        "  provide k {\n"
        "    fn get() { let x: Int = 1; return x }\n"
        "  }\n"
        "}\n",
        "t.rvl",
    )
    compile_source("fn f() -> Float { let x: Int = 1; return x }\n", "t.rvl")


def test_matching_types_untouched():
    compile_source(_provide("[1.0]", returns="List[Float]"), "t.rvl")
    compile_source(_provide("xs", returns="List[Int]").replace(
        "fn get() = xs", "fn get() { let xs: List[Int] = [1]; return xs }"), "t.rvl")

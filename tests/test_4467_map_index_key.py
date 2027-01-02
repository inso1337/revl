"""P4-TC-009 (issue #4467): a `Map[K, V]` subscript never checked the key type.

`infer_ast`'s `ExprIndex` branch checked the index type for `List`/`Str`
targets but the `Map` branch returned the value type with no key check, so
`fn f(m: Map[Str, Int]) -> Int { return m[1] }` compiled and failed at
runtime with a KeyError (or, on tiers that coerce, silently). The same gap
existed in `infer_ir`'s `"index"` arm (stratum 3, provide-method bodies).

Both arms now refuse a known key type that the index type cannot flow into,
mirroring the item-404 parity pattern the `List`/`Str` index refusal uses:
the check fires in check position (`filename` given) and stays best-effort
in infer position, and the refusal is the ordinary `T1` mismatch.

Scoped to P4-TC-009 only; the other findings in #4467 stay open.
"""

import pytest

from revl import RevlError, compile_source


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as info:
        compile_source(src, "t.rvl")
    return info.value


REPRODUCER = "fn f(m: Map[Str, Int]) -> Int { return m[1] }\n"

STRATUM3 = (
    "service K { fn get(m: Map[Str, Int]) -> Int }\n"
    "component C provides k: K {\n"
    "  provide k {\n"
    "    fn get(m) = m[1]\n"
    "  }\n"
    "}\n"
)


def test_map_key_mismatch_refused_in_return_position():
    err = _refusal(REPRODUCER)
    assert err.code == "T1"
    assert "index expects `Str`, got `Int`" in err.message


def test_map_key_mismatch_refused_in_let_position():
    err = _refusal("fn f(m: Map[Str, Int]) -> Int { let v = m[1]; return 0 }\n")
    assert "index expects `Str`, got `Int`" in err.message


def test_provide_method_body_refused_stratum3():
    """The infer_ir `index` arm (stratum 3) refuses the same expression."""
    err = _refusal(STRATUM3)
    assert err.code == "T1"
    assert "index expects `Str`, got `Int`" in err.message
    assert err.line == 4


def test_matching_key_types_still_compile():
    compile_source('fn f(m: Map[Str, Int]) -> Int { return m["a"] }\n', "t.rvl")
    compile_source("fn f(m: Map[Int, Str]) -> Str { return m[1] }\n", "t.rvl")
    compile_source(STRATUM3.replace("m[1]", 'm["a"]'), "t.rvl")


def test_wildcard_key_type_still_compiles():
    """A documented two-way type as the key keeps its laundering (item 180)."""
    compile_source("fn f(m: Map[Any, Int]) -> Int { return m[1] }\n", "t.rvl")


def test_list_index_behavior_unchanged():
    compile_source("fn f(xs: List[Int]) -> Int { return xs[0] }\n", "t.rvl")
    err = _refusal('fn f(xs: List[Int]) -> Int { return xs["a"] }\n')
    assert "index expects `Int`, got `Str`" in err.message

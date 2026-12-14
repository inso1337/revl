"""One naming rule for the builtin text surface, and refusals that name the
spelling the author meant (issue #3494).

The rule (docs/stdlib-2.0.md, The surface):

1. A builtin method that shares its name with a TypeScript `String` or
   `Array` prototype method keeps the TypeScript spelling, with revl's
   code-point and value semantics (`push` returns a new list).
2. Every builtin method revl adds is snake_case. `codepoint_at` is the one
   snake_case name with a TypeScript twin (`codePointAt`), pinned here as an
   exception rather than renamed.
3. Every stdlib free function is snake_case.

Nothing is renamed. A refused method whose name is a known near name of a
real one (`lastIndexOf`, `toString`, `toUpperCase`, ...) is refused with the
right spelling in the message's first line, from `lower._NEAR_NAMES`, and a
plain sentence for the author.
"""

import re
from pathlib import Path

import pytest

from revl import compile_source, lower
from revl.errors import RevlError

ROOT = Path(__file__).resolve().parents[1]

#: Rule 1: the builtin methods spelled as TypeScript spells them. Closed: a new
#: camelCase builtin must be a TypeScript String/Array method and join here.
TS_SPELLED = frozenset({
    "length", "push", "slice", "charAt", "charCodeAt", "indexOf", "concat",
    "split", "join", "repeat", "startsWith", "endsWith", "trim",
})

#: Rule 2's one pinned exception: TypeScript has `codePointAt`; revl's index
#: counts code points, and the name says so.
PINNED_EXCEPTIONS = frozenset({"codepoint_at"})

_SNAKE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")


def _refusal(source: str) -> RevlError:
    with pytest.raises(RevlError) as err:
        compile_source(source, "g.rvl")
    return err.value


# ---------------------------------------------------------------- the rule

def test_every_builtin_method_follows_the_naming_rule():
    wrong = sorted(m for m in lower._BUILTIN_METHODS
                   if m not in TS_SPELLED and not _SNAKE.match(m))
    assert wrong == [], f"neither TypeScript-spelled nor snake_case: {wrong}"


def test_the_typescript_allowlist_and_the_exception_are_real_builtins():
    assert TS_SPELLED <= set(lower._BUILTIN_METHODS)
    assert PINNED_EXCEPTIONS <= set(lower._BUILTIN_METHODS)


def test_the_rule_check_catches_a_new_camelcase_builtin():
    # a control: the check above is aimed, not silent
    assert not _SNAKE.match("toUpper") and "toUpper" not in TS_SPELLED
    assert _SNAKE.match("codepoint_at") and _SNAKE.match("to_int32")


def test_every_stdlib_free_function_in_the_pointer_table_is_snake_case():
    names = {n for fns in lower._STDLIB_FREE_FNS.values() for n in fns}
    assert sorted(n for n in names if not _SNAKE.match(n)) == []


def test_str_helpers_that_exist_are_in_the_free_function_table():
    """`upper`, `lower`, `lines` and `slice_from` are `pub fn`s of
    stdlib/str.rvl, so a refused `s.upper()` names them."""
    assert {"upper", "lower", "lines", "slice_from"} <= \
        lower._STDLIB_FREE_FNS["stdlib/str.rvl"]


# ----------------------------------------------------------- the near names

def _targets_known(target: str) -> bool:
    return (target in lower._BUILTIN_METHODS or target == "try"
            or any(target in fns for fns in lower._STDLIB_FREE_FNS.values()))


def test_the_near_name_table_is_not_empty():
    assert {("Str", "lastIndexOf"), ("Int", "toString")} <= \
        set(lower._NEAR_NAMES)


def test_every_near_name_targets_a_real_builtin_or_stdlib_function():
    unknown = sorted((key, target) for key, (target, _call, _mod)
                     in lower._NEAR_NAMES.items() if not _targets_known(target))
    assert unknown == []


def test_every_near_name_module_is_the_targets_module():
    for key, (target, _call, mod) in lower._NEAR_NAMES.items():
        if mod is None:
            assert target in lower._BUILTIN_METHODS, key
        else:
            assert target in lower._STDLIB_FREE_FNS[mod], key


def test_no_near_name_is_itself_a_builtin():
    """Both component refusal sites return early for a builtin name, so a row
    keyed by one could never fire."""
    assert sorted(w for _fam, w in lower._NEAR_NAMES
                  if w in lower._BUILTIN_METHODS) == []


# ------------------------------------------------- the issue's two programs

def test_last_index_of_names_the_free_function_in_the_first_line():
    e = _refusal('test "last index" {\n'
                 '  assert "a/b/c".lastIndexOf("/") == 3\n}\n')
    assert e.message == ("no builtin method `lastIndexOf` on values; use "
                         "`last_index_of(s, x)` from stdlib/str.rvl")
    assert (e.hint or "").startswith("the stdlib surface is charAt")
    assert e.plain == ("`lastIndexOf` is not a method here: write "
                       "`last_index_of(s, x)` instead.")


def test_to_string_names_to_str_in_the_first_line():
    e = _refusal('test "t" {\n  let n = 3\n  assert n.toString() == "3"\n}\n')
    assert e.message == "no builtin method `toString` on values; use `.to_str()`"
    assert e.plain == "`toString` is not a method here: write `.to_str()` instead."


@pytest.mark.parametrize("source,pointer", [
    ('let s = "Ab" assert s.toUpperCase() == "AB"', "use `upper(s)` from stdlib/str.rvl"),
    ('let s = "Ab" assert s.toLowerCase() == "ab"', "use `lower(s)` from stdlib/str.rvl"),
    ('let s = "a\\nb" assert s.lines() == ["a", "b"]', "use `lines(s)` from stdlib/str.rvl"),
    ('let s = " a" assert s.strip() == "a"', "use `.trim()`"),
    ('let s = "ab" assert s.starts_with("a")', "use `.startsWith(p)`"),
    ('let s = "ab" assert s.index_of("b") == 1', "use `.indexOf(v)`"),
    ('let xs = [1] assert xs.includes(1)', "use `list_contains(xs, x)` from stdlib/list.rvl"),
    ('let xs = [1] assert xs.append(2) == [1, 2]', "use `xs = xs.push(x)`"),
    ('let xs = [1] assert xs.len() == 1', "use `.length()`"),
])
def test_near_names_in_a_fn_body(source, pointer):
    e = _refusal(f'test "t" {{ {source} }}\n')
    assert e.message.endswith(f"; {pointer}"), e.message


def test_an_unknown_method_keeps_the_plain_refusal():
    e = _refusal('test "t" { let s = "a" assert s.frobnicate() == "a" }\n')
    assert e.message.startswith(
        "no builtin method `frobnicate` on values — the stdlib surface is ")
    assert "records carry data, not methods" in (e.hint or "")
    assert e.plain == ("`frobnicate` is not a method here: call a function "
                       "as `f(x)` instead.")


# --------------------------------------------- the two component-body sites

_COMPONENT = (
    "service Math {{ fn f(n: Int) -> Str }}\n"
    "component C provides math: Math {{\n"
    "  provide math {{ fn f(n) = {body} }}\n"
    "}}\n")


def test_a_component_body_value_method_gets_the_near_name():
    e = _refusal(_COMPONENT.format(body="n.toString()"))
    assert e.message == "no builtin method `toString` on `Int`; use `.to_str()`"
    assert e.code == "T1"
    assert e.plain == "`toString` is not a method here: write `.to_str()` instead."


def test_a_component_body_unknown_value_method_keeps_its_message():
    e = _refusal(_COMPONENT.format(body="n.frob()"))
    assert e.message.startswith(
        "no builtin method `frob` on `Int` — the stdlib surface is ")
    assert e.plain == ("`frob` is not a method here: call a function as "
                       "`f(x)` instead.")


def test_a_component_body_record_method_carries_a_plain_sentence():
    src = ("service S { fn go(n: Int) -> Str }\n"
           "component C provides s: S {\n"
           "  provide s {\n"
           "    fn go(n: Int) {\n"
           "      let r = { x: n }\n"
           "      return r.toString()\n"
           "    }\n"
           "  }\n"
           "}\n")
    e = _refusal(src)
    assert e.message.startswith("no builtin method `toString` on values — ")
    assert e.plain == ("`toString` is not a method here: call a function as "
                       "`f(x)` instead.")

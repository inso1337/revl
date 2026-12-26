"""A secret held in a container parameter keeps its taint (issue #4014).

A parameter declared `Secret[T]` carries `confidential` inside its own body,
so the body cannot hand it to a disclosure sink. A parameter that holds the
secret one level in (`Opt[Secret[T]]`, `List[Secret[T]]`,
`Map[K, Secret[T]]`) was a declared receiver at the call site but read as a
clean value inside the body, so a `match` binder, a `for` loop variable or an
element read of it reached every sink unrefused.

The parameter now carries the origin wherever its declared type holds a
`Secret` the value itself reaches, and the binders drawn from it inherit it
through the existing flow rules.
"""

from __future__ import annotations

import pathlib

import pytest

from revl import RevlError
from revl.compiler import compile_source
from revl.parser import Parser
from revl.taint import CONFIDENTIAL_ORIGIN, extract_and_normalize

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_MODULES = {
    "stdlib/json.rvl": (_ROOT / "stdlib" / "json.rvl").read_text(encoding="utf-8"),
}
_USE = 'use "stdlib/json.rvl" { json_parse, json_stringify, DecodeError }\n'
_LOG = 'extern emission[log] fn logit(m: Str) -> Int = @py { return 0 }\n'

# The two functions of the issue, as written there.
LEAK_OPT = _USE + """\
fn leak_opt(o: Opt[Secret[Str]]) -> Str {
  match o {
    Some(t) => json_stringify(t),
    None => ""
  }
}
"""
LEAK_LIST = _USE + """\
fn leak_list(xs: List[Secret[Str]]) -> Str {
  var s = ""
  for (x of xs) { s = json_stringify(x) }
  return s
}
"""


def _code(src: str) -> str | None:
    try:
        compile_source(src, "m.rvl", modules=_MODULES)
    except RevlError as err:
        return getattr(err, "code", None)
    return None


def _fn(param: str, body: str, returns: str = "Str") -> str:
    return _USE + _LOG + f"fn f({param}) -> {returns} {{\n{body}\n}}\n"


def _op(ptype: str, body: str) -> str:
    """A service operation whose parameter is declared `ptype`, implemented by
    a provide method that logs from its body."""
    return (
        _LOG + f"service Ops {{ emission fn go(o: {ptype}) -> Int }}\n"
        "component Agent provides ops: Ops {\n"
        "  provide ops {\n"
        "    fn go(o) {\n" + body + "\n      return 0\n    }\n"
        "  }\n}\n"
    )


# -- the issue's two functions ----------------------------------------------

def test_the_issue_match_binder_over_an_opt_of_secret_is_refused():
    assert _code(LEAK_OPT) == "G-SECRET-FLOW"


def test_the_issue_loop_variable_over_a_list_of_secret_is_refused():
    assert _code(LEAK_LIST) == "G-SECRET-FLOW"


def test_a_returned_match_over_an_opt_of_secret_is_refused():
    src = _fn("o: Opt[Secret[Str]]",
              '  return match o { Some(t) => json_stringify(t), None => "" }')
    assert _code(src) == "G-SECRET-FLOW"


@pytest.mark.parametrize("param,body", [
    ("o: Opt[Secret[Str]]",
     '  return match o { Some(t) => encode t, None => encode "" }'),
    ("xs: List[Secret[Str]]",
     '  var s = encode ""\n  for (x of xs) { s = encode x }\n  return s'),
])
def test_an_encode_of_the_binder_is_refused(param, body):
    assert _code(_fn(param, body, returns="Any")) == "G-SECRET"


# -- the taint pass itself ---------------------------------------------------

@pytest.mark.parametrize("ptype", [
    "Secret[Str]", "Opt[Secret[Str]]", "List[Secret[Str]]",
    "Map[Str, Secret[Str]]", "Opt[List[Secret[Str]]]",
    "Result[Secret[Str], Str]",
])
def test_the_taint_model_seeds_the_parameter_as_confidential(ptype):
    program = Parser(f"fn f(a: Str, p: {ptype}) -> Int {{ return 0 }}\n"
                     f"service S {{ fn op(a: Str, p: {ptype}) -> Int }}\n",
                     "m.rvl").parse()
    model = extract_and_normalize(program)
    assert model.confidential_params.get("f") == {1: CONFIDENTIAL_ORIGIN}
    assert model.confidential_params.get("op") == {1: CONFIDENTIAL_ORIGIN}


@pytest.mark.parametrize("ptype", [
    "Str", "Opt[Str]", "List[Str]", "Map[Str, Str]", "Fn[Secret[Str], Int]",
])
def test_the_taint_model_leaves_a_parameter_with_no_secret_clean(ptype):
    program = Parser(f"fn f(p: {ptype}) -> Int {{ return 0 }}\n"
                     f"service S {{ fn op(p: {ptype}) -> Int }}\n",
                     "m.rvl").parse()
    model = extract_and_normalize(program)
    assert "f" not in model.confidential_params
    assert "op" not in model.confidential_params


# -- element reads and nested shapes ----------------------------------------

@pytest.mark.parametrize("param,body", [
    ("xs: List[Secret[Str]]", "  return json_stringify(xs[0])"),
    ("xs: List[Secret[Str]]", "  let [a, b] = xs\n  return json_stringify(a)"),
    ("m: Map[Str, Secret[Str]]", '  return json_stringify(m["k"])'),
    ("m: Map[Str, Secret[Str]]",
     '  let v = m["k"]\n  return json_stringify(v)'),
    ("m: Map[Str, Secret[Str]]",
     '  var s = ""\n  for (k of m.keys()) { s = json_stringify(m[k]) }\n'
     "  return s"),
    ("o: Opt[List[Secret[Str]]]",
     '  return match o { Some(xs) => json_stringify(xs[0]), None => "" }'),
    ("xs: List[List[Secret[Str]]]",
     '  var s = ""\n'
     "  for (ys of xs) { for (y of ys) { s = json_stringify(y) } }\n"
     "  return s"),
    ("r: Result[Secret[Str], Str]",
     "  return match r { Ok(t) => json_stringify(t), Err(e) => e }"),
    ("o: Opt[Secret[Str]]",
     '  let p = o\n'
     '  return match p { Some(t) => json_stringify(t), None => "" }'),
    ("o: Opt[Secret[Str]]", "  return json_stringify(o)"),
])
def test_a_binder_drawn_from_a_secret_container_is_refused(param, body):
    assert _code(_fn(param, body)) == "G-SECRET-FLOW"


def test_an_element_passed_to_a_plain_parameter_is_refused():
    src = (_USE + "fn take(x: Str) -> Int { return 1 }\n"
           "fn f(xs: List[Secret[Str]]) -> Int {\n"
           "  var n = 0\n  for (x of xs) { n = n + take(x) }\n  return n\n}\n")
    assert _code(src) == "G-SECRET-FLOW"


@pytest.mark.parametrize("ptype,body", [
    ("Opt[Secret[Str]]",
     "      let r = match o { Some(t) => emit logit(t), None => 0 }"),
    ("List[Secret[Str]]", "      for (x of o) { let r = emit logit(x) }"),
    ("Map[Str, Secret[Str]]", '      let r = emit logit(o["k"])'),
])
def test_a_provide_method_logging_the_binder_is_refused(ptype, body):
    assert _code(_op(ptype, body)) == "G-SECRET-FLOW"


# -- controls ----------------------------------------------------------------

def test_a_direct_secret_parameter_is_refused_as_before():
    src = _fn("s: Secret[Str]", "  return json_stringify(s)")
    assert _code(src) == "G-SECRET-FLOW"
    assert _code(_op("Secret[Str]", "      let r = emit logit(o)")) \
        == "G-SECRET-FLOW"
    assert _code(_fn("s: Secret[Str]", "  return encode s", "Any")) == "G-SECRET"


@pytest.mark.parametrize("param,body", [
    ("o: Opt[Str]",
     '  return match o { Some(t) => json_stringify(t), None => "" }'),
    ("xs: List[Str]",
     '  var s = ""\n  for (x of xs) { s = json_stringify(x) }\n  return s'),
    ("m: Map[Str, Str]", '  return json_stringify(m["k"])'),
])
def test_a_container_with_no_secret_still_compiles(param, body):
    assert _code(_fn(param, body)) is None


def test_a_provide_method_over_a_plain_container_still_compiles():
    body = "      let r = match o { Some(t) => emit logit(t), None => 0 }"
    assert _code(_op("Opt[Str]", body)) is None


def test_a_function_typed_parameter_naming_a_secret_stays_clean():
    """`Fn[Secret[Str], Int]` says what the closure is called with, not what
    it holds, so it seeds nothing."""
    src = _fn("g: Fn[Secret[Str], Int], s: Str", "  return json_stringify(s)")
    assert _code(src) is None


def test_a_secret_container_handed_to_a_declared_receiver_compiles():
    """The declared receiver is still the one crossing that admits it: the
    whole container to a parameter of the same shape, an element to a
    `Secret[T]` parameter."""
    src = (_USE + "fn count(xs: List[Secret[Str]]) -> Int { return 1 }\n"
           "fn one(x: Secret[Str]) -> Int { return 1 }\n"
           "fn f(xs: List[Secret[Str]]) -> Int {\n"
           "  var n = count(xs)\n  for (x of xs) { n = n + one(x) }\n"
           "  return n\n}\n")
    assert _code(src) is None


def test_a_secret_container_that_reaches_no_sink_compiles():
    src = (_USE + "fn f(o: Opt[Secret[Str]], xs: List[Secret[Str]]) -> Int {\n"
           "  let n = match o { Some(t) => 1, None => 0 }\n"
           "  return n + xs.length\n}\n")
    assert _code(src) is None

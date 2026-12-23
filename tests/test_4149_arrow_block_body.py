"""Issue #4149: an arrow with a statement block is refused as what it is.

`(x: Int) => { let y = x + 1 … }` read the `{` as a record literal and told the
author that `let` cannot name a field. Both parsers now say that an arrow body
is one expression, at the line of the `{`, and records stay arrow bodies.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import RevlError, compile_source  # noqa: E402
from revl.parser import ExprRecordUpdate, Parser  # noqa: E402
import test_selfhost_lower as gate  # noqa: E402
import test_selfhost_parser as exprs  # noqa: E402

MESSAGE = "an arrow body is one expression; use a named fn for statements"


@pytest.fixture(scope="module")
def admit():
    return gate._exec_emitted()["admit_src"]


@pytest.fixture(scope="module")
def parser_ns():
    return exprs._exec_emitted()


def _program(arrow: str) -> str:
    return f"fn f() -> Int {{\n  let g = {arrow}\n  return 1\n}}\n"


# Every arrow form. The `{` is on line 2 and the statement on line 3.
FORMS = {
    "typed parameter": "(x: Int) => {\n    let y = x\n    return y\n  }",
    "typed return": "(x: Int): Int => {\n    let y = x\n    return y\n  }",
    "untyped parameters": "(x, z) => {\n    let y = x\n    return y\n  }",
    "bare parameter": "x => {\n    let y = x\n    return y\n  }",
    "no parameters": "() => {\n    let y = 1\n    return y\n  }",
    "call argument": "h([1], (x: Int) => {\n    let y = x\n    return y\n  })",
    "method argument": "xs.map(x => {\n    let y = x\n    return y\n  })",
    "nested arrow": "(x: Int) => (z: Int) => {\n    let y = x\n    return y\n  }",
    "record field": "{ k: x => {\n    let y = x\n    return y\n  } }",
}

# Every keyword that can start a statement, in a fn body or a component body.
STATEMENTS = {
    "let": "let y = x return y",
    "var": "var y = x return y",
    "return": "return x",
    "if": "if (x > 0) { return 1 } return 2",
    "if value": "if (x > 0) { 1 } else { 2 }",
    "while": "while (true) { break }",
    "for": "for (y of x) { continue }",
    "match": "match x { _ => 1 }",
    "try": "try h(x)",
    "assert": "assert x > 0",
    "break": "break",
    "continue": "continue",
    "fail": "fail \"no\"",
    "emit": "emit h(x)",
    "await": "await h(x)",
    "effect": "effect h(x) undo h(x)",
    "verified": "verified effect h(x)",
    "subscribe": "subscribe x undo h(x)",
    "every": "every 5 { emit h(x) }",
    "after": "after 5 { emit h(x) }",
    "provide": "provide s { }",
    "handoff": "handoff x",
    "let with a bitwise or": "let y = x | 1 return y",
}

# No keyword, but no record literal can open with a call either.
CALLS = {
    "call": "foo()",
    "method call": "a.b.push(x) return x",
}


def _assert_both_refuse(admit, src: str, line: int) -> None:
    with pytest.raises(RevlError) as exc:
        compile_source(src)
    assert (exc.value.message, exc.value.line) == (MESSAGE, line)
    assert "`fn step(...) { ... }`" in exc.value.hint
    assert "reserved keyword" not in exc.value.hint
    assert admit(src) == "BAD|" + MESSAGE


@pytest.mark.parametrize("arrow", FORMS.values(), ids=FORMS.keys())
def test_every_arrow_form_names_the_arrow_body(admit, arrow):
    _assert_both_refuse(admit, _program(arrow), 2)


@pytest.mark.parametrize("body", [*STATEMENTS.values(), *CALLS.values()],
                         ids=[*STATEMENTS, *CALLS])
def test_every_statement_opening_names_the_arrow_body(admit, body):
    _assert_both_refuse(admit, _program(f"(x: Int) => {{ {body} }}"), 2)


# The other bodies an arrow can stand in, each with rules of its own for a
# statement keyword (`fail`, `await`, `emit`). The arrow is on line 4.
HOSTS = {
    "provide method": (
        "service S { fn go(x: Int) -> Int }\n"
        "component C provides s: S {\n"
        "  provide s { fn go(x) {\n"
        "    let g = ARROW\n"
        "    return x\n"
        "  } }\n}\n"),
    "test": ("fn h(x: Int) -> Int { return x }\n\n"
             "test \"t\" {\n  let g = ARROW\n  assert h(1) == 1\n}\n"),
    "component effect": (
        "service S { fn go(x: Int) -> Int }\n"
        "component C {\n"
        "  let m = effect Map.new() undo m.drop()\n"
        "  let r = effect m.open(1, ARROW) undo r.drop()\n"
        "}\n"),
    "bare argument after a comma": (
        "\n\nfn f(x: Int) -> Int {\n  return h(1, ARROW)\n}\n"),
}


@pytest.mark.parametrize("body", [*STATEMENTS.values(), *CALLS.values()],
                         ids=[*STATEMENTS, *CALLS])
@pytest.mark.parametrize("host", HOSTS.values(), ids=HOSTS.keys())
def test_every_host_body_names_the_arrow_body(admit, host, body):
    _assert_both_refuse(admit, host.replace("ARROW", f"y => {{ {body} }}"), 4)


# Surroundings of an arrow whose block is still refused, whatever the message.
SURROUNDINGS = {
    "record update": "{ r | a = ARROW }",
    "nested update": "{ r | a = { s | b = ARROW } }",
    "endorse argument": "endorse[web](ARROW)",
    "after an endorse": "h(endorse[web](r), ARROW)",
    "endorsed update": "endorse[web]({ r | a = ARROW })",
    "decode": "h(decode T from r, ARROW)",
    "encode": "h(encode r, ARROW)",
    "match arm": "match o { None => ARROW, _ => 2 }",
    "nested arrow": "{ r | a = (z) => ARROW }",
}
# A body, and the hosts whose statement rules read its keyword.
REFUSED_IN = [
    ("fail \"no\"", "fn"), ("fail \"no\"", "provide method"),
    ("fail \"no\"", "test"), ("await h(x)", "provide method"),
    ("let y = await h(x) y", "provide method"), ("emit h(x)", "test"),
    ("if (x > 0) { fail \"no\" }", "fn"),
]


@pytest.mark.parametrize("head", ["x", "(x: Int)"])
@pytest.mark.parametrize("around", SURROUNDINGS.values(), ids=SURROUNDINGS.keys())
@pytest.mark.parametrize("body,host", REFUSED_IN)
def test_an_arrow_block_is_still_refused_in_any_surrounding(
        admit, body, host, around, head):
    src = HOSTS.get(host, _program("ARROW")).replace("ARROW", around)
    src = src.replace("ARROW", f"{head} => {{ {body} }}")
    with pytest.raises(RevlError):
        compile_source(src)
    assert admit(src).startswith(("BAD|", "A1|"))


def test_a_bare_arrow_in_an_if_branch_names_the_arrow_body(admit):
    _assert_both_refuse(
        admit, _program('if (c) { x => { fail "no" } } else { h }'), 2)
    _assert_both_refuse(
        admit, _program('if (c) { h } else { x => { fail "no" } }'), 2)


@pytest.mark.parametrize("arm", ["Some(v)", "None", "_"])
def test_fail_in_a_match_block_arm_keeps_its_message(admit, arm):
    src = ("fn f(o: Opt[Int]) -> Int {\n  return match o {\n    Zero => 0,\n"
           f"    {arm} => {{ fail \"no\" }},\n  }}\n}}\n")
    message = "`fail` is only allowed in a component activation body (A8)"
    with pytest.raises(RevlError) as exc:
        compile_source(src)
    assert exc.value.message == message
    assert admit(src) == "BAD|" + message


@pytest.mark.parametrize("body", [*STATEMENTS.values(), *CALLS.values()],
                         ids=[*STATEMENTS, *CALLS])
@pytest.mark.parametrize("head", ["x", "(x: Int)"])
def test_the_selfhost_expression_parser_gives_the_message(parser_ns, head, body):
    node = parser_ns["parse_expr_str"](f"{head} => {{ {body} }}")
    assert type(node).__name__ == "Bad"
    assert [getattr(node, slot) for slot in node.__slots__] == [MESSAGE]


# Bodies that are records today and must stay records.
RECORDS = [
    "x => { a: x }",
    "(x: Int) => { a: x }",
    "() => { }",
    "x => { a: { b: x }, c: { } }",
    "x => { lets: x, returned: 1, iff: 2, form: 3, trying: 4 }",
    "x => { a: x => { b: x } }",
    # the keywords a record field may be named
    "x => { realm: 1, intercept: 2, isolate: 3, in: 4, with: 5, component: 6,"
    " config: 7, requires: 8 }",
    # functional updates, whose base may start with an expression keyword
    "x => { x | a = 1 }",
    "x => { mk(x) | a = 1 }",
    "x => { x.b.mk() | a = 1 }",
    "x => { if (x.ok) { x } else { y } | a = 1 }",
    "x => { match x { _ => y } | a = 1 }",
]


@pytest.mark.parametrize("src", RECORDS)
def test_a_record_arrow_body_still_parses(parser_ns, src):
    node = exprs._ref_parse(src)
    rendered = parser_ns["parse_render"](src)
    assert "(bad)" not in rendered
    if isinstance(node.body, ExprRecordUpdate):
        assert "(update " in rendered
    else:
        assert rendered == exprs._render(node)


@pytest.mark.parametrize("body,message", [
    ("{ x }", "expected :, found '}'"),
    ("{ 1 + 2 }", "expected ident, found 1"),
    ("{ type: 1 }", "expected ident, found 'type'"),
    ("{ n = x }", "a closure cannot assign to `n`: captures are by value, "
                  "not by reference (G6)"),
])
def test_other_openings_keep_their_message(body, message):
    with pytest.raises(RevlError) as exc:
        Parser(_program(f"(x: Int) => {body}"), "t.rvl").parse()
    assert exc.value.message == message


def test_a_match_block_arm_is_not_an_arrow_body(admit):
    src = ("fn f(o: Opt[Int]) -> Int {\n  return match o {\n"
           "    Some(v) => { let y = v + 1 y },\n    None => 0,\n  }\n}\n")
    compile_source(src)
    assert admit(src) == ""


def test_the_way_out_compiles(admit):
    src = ("fn step(x: Int) -> Int {\n  let y = x + 1\n  return y * 2\n}\n"
           "fn f() -> Int {\n  let g = step\n  return g(1)\n}\n")
    compile_source(src)
    assert admit(src) == ""

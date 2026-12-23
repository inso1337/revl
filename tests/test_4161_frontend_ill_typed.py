"""Ill-typed expressions both checkers refuse before any backend sees them
(issue #4161).

The frontend accepted each program in `REFUSED`: the wasm tier refused it and
the other tiers emitted it as written. Each case is one program, compiled by the
reference and by `selfhost/lower.rvl`, and holds the tag and the whole message
of both. The reference sets no code on a few of these; the self-host spells
that as the tag TYPE.

`ADMITTED` holds the neighbouring programs that stay valid on both.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402
from revl.errors import RevlError  # noqa: E402


@pytest.fixture(scope="module")
def gate():
    """`selfhost/lower.rvl`'s `admit_src`, run under the python backend."""
    ir = compiled_ir(ROOT / "selfhost" / "lower.rvl")
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_lower_4161", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_lower.py", "exec"), namespace)
    finally:
        if previous is None:
            del sys.modules["runtime"]
        else:
            sys.modules["runtime"] = previous
    return namespace["admit_src"]


# `note` has no result.
HEAD = """fn note(n: Int) { }
fn take(u: Int) -> Int { return u }
fn id[T](x: T) -> T { return x }
type P = { x: Int }
type U = { u: Unit }
type B = Full(Int) | Empty
fn hold(p: P) { }
fn total(xs: List[Int]) -> Int { return 0 }
"""


def _method(body: str) -> str:
    return HEAD + ("service S { fn m(n: Int) -> Int }\ncomponent C provides s: S {\n"
                   "  provide s { fn m(n) { %s } }\n}\n" % body)


NO_RESULT = "`note(...)` returns no result"

# (id, source without HEAD, tag, message)
OPERANDS = [
    ("needle_int32", "fn f(xs: List[Int], n: Int32) -> Int { return xs.indexOf(n) }",
     "T1", "builtin `indexOf` argument expects `Int`, got `Int32`"),
    ("needle_int", "fn f(xs: List[Int32], n: Int) -> Int { return xs.indexOf(n) }",
     "T1", "builtin `indexOf` argument expects `Int32`, got `Int`"),
    ("order_str_int", "fn f(a: Str, n: Int) -> Bool { return a < n }",
     "T1", "`<` cannot order `Str` against `Int`"),
    ("order_int_str", "fn f(a: Str, n: Int) -> Bool { return n >= a }",
     "T1", "`>=` cannot order `Int` against `Str`"),
    ("order_int_int32", "fn f(a: Int, b: Int32) -> Bool { return a <= b }",
     "T1", "`<=` does not mix `Int` and `Int32`"),
    ("order_int32_float", "fn f(a: Int32, b: Float) -> Bool { return a > b }",
     "T1", "`>` does not mix `Int32` and `Float`"),
    ("result_field", "fn f(r: Result[Int, Str]) -> Int { return r.n }",
     "T1", "field access `.n` expects a record, got `Result[Int, Str]`: "
           "a `Result` has no fields"),
    ("list_widths", "fn f(a: Int, b: Int32) -> Int { let xs = [a, b]\n return xs.length() }",
     "T1", "a list literal does not mix `Int` and `Int32`"),
    ("list_widths_receiver", "fn f(a: Int, b: Int32) -> Int { return [b, a].length() }",
     "T1", "a list literal does not mix `Int32` and `Int`"),
    ("list_widths_iterated", "fn f(a: Int, b: Int32) { for (x of [a, b]) { } }",
     "T1", "a list literal does not mix `Int` and `Int32`"),
]

VALUES = [
    ("let", "fn f(n: Int) { let u = note(n) }",
     "T1", f"`let u` expects a value, got `Unit`: {NO_RESULT}"),
    ("let_typed", "fn f(n: Int) { let u: Int = note(n) }",
     "T1", "`let u: Int` expects `Int`, got `Unit`"),
    ("let_match", "fn f(o: Opt[Int]) { let u = match o { Some(v) => note(v), None => note(0) } }",
     "T1", f"`let u` expects a value, got `Unit`: {NO_RESULT}"),
    ("let_payload", "fn f(n: Int) { let u = Some(note(n)) }",
     "T1", f"`let u` expects a value, got `Unit`: {NO_RESULT}"),
    ("assignment", "fn f(n: Int) { var x = 1\n x = note(n) }",
     "T1", "assignment to `x` (a `Int` variable) expects `Int`, got `Unit`"),
    ("return", "fn f(n: Int) -> Int { return note(n) }",
     "T1", "this function's return expects `Int`, got `Unit`"),
    ("argument", "fn f(n: Int) -> Int { return take(note(n)) }",
     "T1", "argument 1 of `take(...)` expects `Int`, got `Unit`"),
    ("generic_argument", "fn f(n: Int) { let u = id(note(n)) }",
     "T1", f"`let u` expects a value, got `Unit`: {NO_RESULT}"),
    ("if_condition", "fn f(n: Int) { if (note(n)) { } }",
     "T1", "`if` condition expects `Bool`, got `Unit`"),
    ("while_condition", "fn f(n: Int) { while (note(n)) { } }",
     "T1", "`while` condition expects `Bool`, got `Unit`"),
    ("ternary_condition", "fn f(n: Int) -> Int { return note(n) ? 1 : 2 }",
     "T1", f"the condition of `? :` expects a value, got `Unit`: {NO_RESULT}"),
    ("assert", "fn f(n: Int) { assert note(n) }",
     "T1", "`assert` condition expects `Bool`, got `Unit`"),
    ("constructor_some", "fn f(n: Int) -> Opt[Int] { return Some(note(n)) }",
     "T1", "this function's return expects `Opt[Int]`, got `Opt[Unit]`"),
    ("constructor_case", "fn f(n: Int) -> B { return Full(note(n)) }",
     "T1", "`Full(...)` payload expects `Int`, got `Unit`"),
    ("operand", "fn f(n: Int) -> Int { return note(n) + 1 }",
     "T1", "operand of `+` expects `Int, Float, Int32 or Str`, got `Unit`"),
    ("negated", "fn f(n: Int) -> Int { return -note(n) }",
     "T1", "operand of unary `-` expects `Int`, got `Unit`"),
    ("list_element", "fn f(n: Int) -> List[Int] { return [note(n)] }",
     "T1", "element of `List[Int]` expects `Int`, got `Unit`"),
    ("list_element_argument", "fn f(n: Int) -> Int { return total([1, note(n)]) }",
     "T1", f"argument 1 of `total(...)` expects a value, got `Unit`: {NO_RESULT}"),
    ("record_field", "fn f(n: Int) -> P { return { x: note(n) } }",
     "T1", "field `x` of `P` expects `Int`, got `Unit`"),
    ("record_field_let", "fn f(n: Int) { let r = { x: note(n) } }",
     "T1", f"`let r` expects a value, got `Unit`: {NO_RESULT}"),
    ("interpolation", "fn f(n: Int) -> Str { return `a${note(n)}` }",
     "T1", f"`${{...}}` expects a value, got `Unit`: {NO_RESULT}"),
    ("match_operand", "fn f(n: Int) -> Int { return match note(n) { Some(v) => 1, None => 0 } }",
     "T1", f"the operand of `match` expects a value, got `Unit`: {NO_RESULT}"),
    ("iterable", "fn f(n: Int) { for (x of note(n)) { } }",
     "TYPE", "`for ... of` iterates a `List[...]`, got `Unit`"),
    ("field_read", "fn f(n: Int) -> Int { return note(n).x }",
     "T1", "field access `.x` expects a record, got `Unit`"),
    ("declared_unit", "extern pure fn w(n: Int) -> Unit = @py { return }\n"
                      "fn f(n: Int) { let u = w(n) }",
     "T1", "`let u` expects a value, got `Unit`: `w(...)` returns no result"),
]

METHODS = [
    ("method_let", "let u = note(n)\n return 1",
     "T1", f"`let u` expects a value, got `Unit`: {NO_RESULT}"),
    ("method_assignment", "var x = 1\n x = note(n)\n return x",
     "T1", f"assignment to `x` expects a value, got `Unit`: {NO_RESULT}"),
    ("method_argument", "return take(note(n))",
     "T1", "argument 1 of `take(...)` expects `Int`, got `Unit`"),
    ("method_if", "if (note(n)) { return 1 }\n return 2",
     "T1", "`if` condition expects `Bool`, got `Unit`"),
    ("method_while", "while (note(n)) { }\n return 2",
     "T1", "`while` condition expects `Bool`, got `Unit`"),
    ("method_iterable", "for (x of note(n)) { }\n return 2",
     "TYPE", "`for ... of` iterates a `List[...]`, got `Unit`"),
    ("method_block_arm", "return match Some(n) { Some(v) => { let u = note(v)\n v }, None => 0 }",
     "T1", f"`let u` expects a value, got `Unit`: {NO_RESULT}"),
    ("method_list_widths", "let a: Int32 = 3.to_int32()\n let xs = [n, a]\n return xs.length()",
     "T1", "a list literal does not mix `Int` and `Int32`"),
]

# A branch with no result leaves the type of the whole unknown, so each of these
# reads has to ask for a value itself.
MIXED = ["(true ? n : note(n))", "(true ? Some(note(n)) : None)",
         "(match Some(n) { Some(v) => note(v), None => \"a\" })"]
READS = ["let u = @", "var x = 1\n x = @", "if (@) { }", "while (@) { }", "for (x of @) { }",
         "let u = take(@)", "let u = id(@)", "let u = @ ? 1 : 2", "let u = @ + 1",
         "let u = 1 == @", "let u = !@", "let u = -@", "let u = [1][@]", "let u = `${@}`",
         "let u = [1].push(@)", "let u = Full(@)", "let u: Opt[Int] = Some(@)",
         "let u = { x: @ }", "let u = match @ { Some(k) => 1, None => 0 }",
         "var z = []\n z = [@]", "let u = (@ ? n : n) + 1",
         "let u = match Some(n) { Some(k) => take(@), None => 0 }"]

REFUSED = [(n, HEAD + s + "\n", t, m) for n, s, t, m in OPERANDS + VALUES]
REFUSED += [(n, _method(s), t, m) for n, s, t, m in METHODS]


@pytest.mark.parametrize("source, tag, message", [c[1:] for c in REFUSED],
                         ids=[c[0] for c in REFUSED])
def test_both_checkers_refuse(gate, source, tag, message):
    with pytest.raises(RevlError) as excinfo:
        compile_source(source, "case.rvl")
    assert (excinfo.value.code or "TYPE", excinfo.value.message) == (tag, message)
    assert gate(source) == f"{tag}|{message}"


def test_a_branch_with_no_result_is_no_value(gate):
    for read in READS:
        for value in MIXED:
            body = read.replace("@", value)
            for source in (HEAD + "fn f(n: Int) { %s }\n" % body,
                           _method(body + "\n return 1")):
                with pytest.raises(RevlError):
                    compile_source(source, "case.rvl")
                assert gate(source) != "", source


ADMITTED = [
    # a call with no result where its value is not needed, or where a `Unit` is
    # what the position asks for
    ("statement", "fn f(n: Int) { note(n) }"),
    ("statement_match", "fn f(o: Opt[Int]) { match o { Some(v) => note(v), None => note(0) } }"),
    ("statement_ternary", "fn f(n: Int) { n > 1 ? note(n) : take(2) }"),
    ("return_no_result", "fn f(n: Int) { return note(n) }"),
    ("return_unit", "fn f(n: Int) -> Unit { return note(n) }"),
    ("let_unit", "fn f(n: Int) { let u: Unit = note(n) }"),
    ("payload_unit", "fn f(n: Int) -> Result[Unit, Str] { return Ok(note(n)) }"),
    ("elements_unit", "fn f(n: Int) -> List[Unit] { return [note(n)] }"),
    ("field_unit", "fn f(n: Int) -> U { return { u: note(n) } }"),
    ("generic_unit", "fn f(n: Int) -> Unit { return id(note(n)) }"),
    ("generic_field_unit", "type G[T] = { g: T }\n"
                           "fn f(n: Int) -> G[Unit] { return { g: note(n) } }"),
    ("parameter_unit", "fn w(u: Unit) { }\nfn f(n: Int) { w(note(n)) }"),
    # a result the declaration does not state has an unknown type, not none
    ("undeclared_result", "fn d(n: Int) { return n * 2 }\n"
                          "fn f(n: Int) -> Int { let x = d(n)\n return take(x) }"),
    ("extern_undeclared", "extern pure fn e(n: Int) = @py { return n }\n"
                          "fn f(n: Int) { let x = e(n) }"),
    # numbers that widen, and widths a declared type settles
    ("order_int_float", "fn f(a: Int, b: Float) -> Bool { return a < b }"),
    ("order_str", "fn f(a: Str, b: Str) -> Bool { return a < b }"),
    ("equal_widths", "fn f(a: Int, b: Int32) -> Bool { return a == b }"),
    ("needle", "fn f(xs: List[Int32], n: Int32) -> Int { return xs.indexOf(n) }"),
    ("list_int_float", "fn f(a: Int, b: Float) -> Int { let xs = [a, b]\n return xs.length() }"),
    ("list_widths_argument", "fn f(a: Int, b: Int32) -> Int { return total([a, b]) }"),
    ("list_widths_return", "fn f(a: Int, b: Int32) -> List[Int] { return [a, b] }"),
]
ADMITTED_METHODS = [
    ("method_heads", "var i = 0\n while (i < n) { i = i + 1 }\n"
                     " for (x of [1, 2]) { if (x > 1) { i = i + x } }\n return i"),
    ("method_unit", "let _: Unit = note(n)\n var o: Opt[Unit] = None\n"
                    " o = Some(note(n))\n return 1"),
    # the loop's `x` is not the `x` of the block above it
    ("method_scopes", "if (n > 1) { let x = 1\n return x }\n"
                      " for (x of [\"a\"]) { if (x == \"a\") { return 3 } }\n return 2"),
]
VALID = [(n, HEAD + s + "\n") for n, s in ADMITTED]
VALID += [(n, _method(s)) for n, s in ADMITTED_METHODS]


@pytest.mark.parametrize("source", [c[1] for c in VALID], ids=[c[0] for c in VALID])
def test_both_checkers_admit(gate, source):
    compile_source(source, "case.rvl")
    assert gate(source) == ""

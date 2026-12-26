"""Issue #3448: a builtin method call whose result is dropped is refused.

WHAT WAS WRONG. `push` returns a new list and leaves its receiver as it was
(docs/stdlib-2.0.md §push). A bare `xs.push(1)` statement lowered to an `expr`
step whose value every tier drops, so the program compiled, ran, and the list
stayed empty. The same held for every builtin method: `m.set(k, v)`,
`s.trim()`, `xs.slice(0, 1)` on their own line did nothing.

WHAT HOLDS NOW. An expression statement that is a builtin method call on a
value is refused with DROPPED_VALUE, in a `fn` or `test` body and in a
component's effect-block setup. The message names the method; for `push`,
`set` and `remove` on a `var` the hint gives the rebinding (`xs = xs.push(1)`).
A host handle keeps its own verbs: `m.remove(k)` on `let m = effect Map.new()
undo m.drop()` (or on a fn-body `let m = Map.new()`) is an effect and still
compiles, though `remove` and `size` are also builtin method names.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_source, diagnostics  # noqa: E402

ISSUE = """fn build() -> Int {
  var xs: List[Int] = []
  xs.push(1)
  xs.push(2)
  return xs.length()
}

test "push: appends" {
  assert build() == 2
}
"""

KEPT = ISSUE.replace("  xs.push(1)\n  xs.push(2)\n",
                     "  xs = xs.push(1)\n  xs = xs.push(2)\n")


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as info:
        compile_source(src, "push_tests.rvl")
    return info.value


# ------------------------------------------------ (1) the issue's program

def test_the_issue_program_is_refused_and_names_the_rebinding():
    err = _refusal(ISSUE)
    assert err.code == "DROPPED_VALUE"
    assert err.line == 3
    assert err.message == ("`xs.push(…)` builds a new list and this line "
                           "drops it: `push` does not change `xs`")
    assert "`xs = xs.push(1)`" in err.hint
    assert err.plain == ("`xs.push(1)` returns a new list and this line drops "
                         "it: write `xs = xs.push(1)` to keep it.")


# ------------------------------------------- (2) the rebinding runs, py + ts

def test_the_rebinding_compiles_and_appends_on_py():
    pytest.importorskip("cordis")
    from revl.test import run_py
    status, detail = run_py(compile_source(KEPT, "push_tests.rvl"))
    assert status == "pass", detail


def test_the_rebinding_appends_on_ts():
    from revl.test import run_ts
    status, detail = run_ts(compile_source(KEPT, "push_tests.rvl"))
    if status == "skip":
        pytest.skip(str(detail))
    assert status == "pass", detail


# ----------------------------------------- every builtin, in a fn or a test

@pytest.mark.parametrize("decl,stmt,needle", [
    ('var m = Map.empty()', 'm.set("k", 1)', "`m = m.set(\"k\", 1)`"),
    ('var m = Map.empty().set("k", 1)', 'm.remove("k")', "`m = m.remove(\"k\")`"),
    ('let s = " a "', "s.trim()", "use the result, or remove the line"),
    ('let xs = [1, 2]', "xs.slice(0, 1)", "use the result, or remove the line"),
    ('let n = 3', "n.to_str()", "use the result, or remove the line"),
    ('let xs = [1, 2]', "xs.length()", "use the result, or remove the line"),
    ('let xs = [1, 2]', "xs.push(3)", "`let next = xs.push(3)`"),
])
def test_a_dropped_builtin_result_is_refused_in_a_fn(decl, stmt, needle):
    err = _refusal(f"fn f() -> Int {{\n  {decl}\n  {stmt}\n  return 0\n}}\n")
    assert err.code == "DROPPED_VALUE", err.message
    assert err.line == 3
    method = stmt.split(".", 1)[1].split("(", 1)[0]
    assert f"`{method}`" in err.message
    assert needle in err.hint, err.hint
    assert err.plain


def test_a_value_map_in_a_fn_is_refused():
    # the design's case (3), fn half: the same two calls a host map takes as
    # effects are dropped values on a Map VALUE
    err = _refusal('fn f() -> Int {\n  let m = Map.empty()\n'
                   '  m.set("k", 1)\n  return 0\n}\n')
    assert err.code == "DROPPED_VALUE"
    err = _refusal('fn f() -> Int {\n  let m = Map.empty().set("k", 1)\n'
                   '  m.remove("k")\n  return 0\n}\n')
    assert err.code == "DROPPED_VALUE"


def test_a_test_body_is_refused_too():
    err = _refusal('test "t" {\n  var xs: List[Int] = []\n  xs.push(1)\n'
                   '  assert xs.length() == 0\n}\n')
    assert err.code == "DROPPED_VALUE"
    assert err.line == 3


def test_a_value_accessor_is_refused():
    # `.str()` on a `Value` lowers to a call of `value_str`, not a builtin node
    err = _refusal("fn f(v: Value) -> Int {\n  v.str()\n  return 0\n}\n")
    assert err.code == "DROPPED_VALUE"


def test_a_receiver_that_is_a_call_is_named_by_its_method():
    err = _refusal("fn g(xs: List[Int]) -> List[Int] { return xs }\n"
                   "fn f(xs: List[Int]) -> Int {\n  g(xs).push(1)\n"
                   "  return 0\n}\n")
    assert err.code == "DROPPED_VALUE"
    assert err.message.startswith("this `push` call builds a new list")


def test_a_let_receiver_gets_the_bind_rewrite_in_both_hint_and_plain():
    err = _refusal("fn f() -> Int {\n  let xs = [1, 2]\n  xs.push(3)\n"
                   "  return 0\n}\n")
    assert "`let next = xs.push(3)`" in err.hint
    assert err.plain == ("`xs.push(3)` returns a new list and this line drops "
                         "it: write `let next = xs.push(3)` to keep it.")


# ------------------------------- a match or conditional used as a statement

_ARMS = "fn f(o: Opt[Int]) -> Int {{\n  var xs: List[Int] = []\n  {}\n  return xs.length()\n}}\n"


@pytest.mark.parametrize("stmt", [
    # every arm's value is dropped
    "match o { Some(v) => xs.push(v), None => xs.push(0), }",
    # a one-statement block arm: its tail is the arm's value
    "match o { Some(v) => { xs.push(1) }, None => xs.length(), }",
    # a block arm with a `let` before the tail
    "match o { Some(v) => { let z = v  xs.push(z) }, None => 0, }",
    # a block arm whose push is a statement before the tail
    "match o { Some(v) => { xs.push(1)  0 }, None => 0, }",
], ids=["plain arms", "one-statement block arm", "let then tail",
        "statement before the tail"])
def test_a_dropped_builtin_in_a_match_arm_is_refused(stmt):
    err = _refusal(_ARMS.format(stmt))
    assert err.code == "DROPPED_VALUE", err.message
    assert err.line == 3
    assert "`push` does not change `xs`" in err.message


def test_a_dropped_builtin_in_a_conditional_expression_is_refused():
    err = _refusal("fn f(b: Bool) -> Int {\n  var xs: List[Int] = []\n"
                   "  b ? xs.push(1) : xs.push(2)\n  return 0\n}\n")
    assert err.code == "DROPPED_VALUE"
    assert "`xs = xs.push(1)`" in err.hint


def test_the_refusal_names_the_arm_line():
    err = _refusal("fn f(o: Opt[Int]) -> Int {\n  var xs: List[Int] = []\n"
                   "  match o {\n    Some(v) => 0,\n    None => xs.push(0),\n"
                   "  }\n  return 0\n}\n")
    assert err.code == "DROPPED_VALUE"
    assert err.line == 5


def test_a_match_whose_arms_keep_or_use_their_values_still_compiles():
    ir = compile_source("""
fn f(o: Opt[Int], k: Str) -> Int {
  var xs: List[Int] = []
  match o { Some(v) => { let m = Map.new()  m.remove(k) }, None => 0, }
  let n = match o { Some(v) => xs.push(v).length(), None => 0, }
  match o { Some(v) => { let ys = xs.push(v)  ys[0] }, None => n, }
  return n
}
""", "arms.rvl")
    assert ir["functions"][0]["name"] == "f"


# --------------------------------------------- component effect-block setup

def test_a_dropped_push_in_component_setup_is_refused():
    err = _refusal("component Store {\n  let seen = effect {\n"
                   "    var xs: List[Int] = []\n    xs.push(1)\n"
                   "    Map.new()\n  } undo seen.drop()\n}\n")
    assert err.code == "DROPPED_VALUE"
    assert err.line == 4
    assert "`xs = xs.push(1)`" in err.hint


def test_a_dropped_set_on_a_value_map_in_component_setup_is_refused():
    err = _refusal("component Store {\n  let seen = effect {\n"
                   "    let m = Map.empty()\n    m.set(\"k\", 1)\n"
                   "    Map.new()\n  } undo seen.drop()\n}\n")
    assert err.code == "DROPPED_VALUE"


def test_a_dropped_push_in_a_match_arm_in_component_setup_is_refused():
    err = _refusal("component Store {\n  let seen = effect {\n"
                   "    var xs: List[Int] = []\n    let o = Some(1)\n"
                   "    match o { Some(v) => xs.push(v), None => xs.push(0), }\n"
                   "    Map.new()\n  } undo seen.drop()\n}\n")
    assert err.code == "DROPPED_VALUE"
    assert err.line == 5


# ------------------------------------ (3) a host handle keeps its own verbs

def test_host_handle_verbs_that_share_a_builtin_name_still_compile():
    # `remove` and `size` are builtin method names AND host Map verbs; on a
    # host handle they are effects, not dropped values. (`set` is not a host
    # Map verb: it is refused as HOST-METHOD there, before this check.)
    ir = compile_source("""
fn host_prov(k: Str) -> Int {
  let m = Map.new()
  m.insert(k, "v")
  m.remove(k)
  return 0
}
component Cache {
  let m = effect Map.new() undo m.drop()
  let warm = effect { m.remove("k")  m.size()  Pool.open("u", 1) } undo warm.close()
}
""", "host.rvl")
    assert ir["functions"][0]["name"] == "host_prov"
    assert ir["components"][0]["name"] == "Cache"


def test_a_kept_result_and_a_value_position_still_compile():
    ir = compile_source("""
fn f(s: Str) -> Int {
  var xs: List[Int] = []
  xs = xs.push(1)
  let ys = xs.push(2)
  let t = s.trim()
  return xs.push(3).length() + ys.length() + t.length()
}
""", "kept.rvl")
    assert ir["functions"][0]["name"] == "f"


# ------------------------------------------- (4) the agent-facing record

def test_the_report_record_carries_the_code_and_a_plain_sentence():
    err = _refusal(ISSUE)
    record = diagnostics.report(err, sources={"push_tests.rvl": ISSUE})
    first = record["diagnostics"][0]
    assert first["code"] == "DROPPED_VALUE"
    assert first["plain"].startswith("`xs.push(1)` returns a new list")
    assert first["category"] == "purity"


def test_revl_explain_answers_for_the_code():
    entry = diagnostics.explain("DROPPED_VALUE")
    assert entry["ok"], entry
    assert entry["category"] == "purity"
    assert "xs = xs.push(x)" in entry["fix"]

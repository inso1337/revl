"""Issue #3840: an untrusted branch condition tainted an inline `if`, but not the
same choice made inside a helper fn.

    let goal = if (manifest.trim() == "release") { "release" } else { "all" }
    shell.run("make " + goal)                         // refused with G9

    fn make_goal(m: Str) -> Str {
      if (m == "release") { return "release" }
      return "all"
    }
    shell.run("make " + make_goal(manifest.trim()))   // compiled

Both programs make the same choice from the same untrusted input, so both get
the same verdict: refused, naming the condition. The rule is that a value a
branch condition CHOSE carries the taint of what that condition read. It holds
wherever the choice is written: an `if` expression, an `if` statement that
assigns or returns, a loop, a `break`, and a helper fn at any call depth.

Declassification is unchanged: a `verified fn` returning `Trusted[T]`, or a
declared `endorse`.
"""

from __future__ import annotations

import pytest

from revl import RevlError
from revl.compiler import compile_source

_PRELUDE = (
    "extern emission[fs] fn read_manifest(p: Str) -> Untrusted[Str] "
    "= @py { return p }\n"
    "extern emission[shell] fn run(cmd: Trusted[Str]) -> Int = @py { return 0 }\n"
    "extern emission[log] fn logit(m: Str) -> Int = @py { return 0 }\n"
)

_READ = "      let manifest = emit read_manifest(u)\n"

_MAKE_GOAL = (
    "fn make_goal(m: Str) -> Str {\n"
    '  if (m == "release") { return "release" }\n'
    '  if (m == "debug") { return "debug" }\n'
    '  return "all"\n'
    "}\n"
)


def _agent(helpers: str, body: str,
           op: str = "emission fn go(u: Str) -> Int") -> str:
    return (
        _PRELUDE + helpers
        + "service Ops { " + op + " }\n"
        + "component Agent provides ops: Ops {\n"
        + "  provide ops {\n"
        + "    fn go(u: Str) {\n" + body + "\n      return 0\n    }\n"
        + "  }\n}\n"
    )


def _make(expr: str) -> str:
    """The body that reads the manifest and runs `make <expr>`."""
    return _READ + f'      let x = emit run("make " + {expr})'


def _refuses(src: str, code: str = "G9") -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "flow.rvl")
    err = excinfo.value
    assert getattr(err, "code", None) == code, (
        f"expected {code}, got {getattr(err, 'code', None)}: {err.message}")
    return err


def _admits(src: str) -> None:
    compile_source(src, "flow.rvl")


# ===========================================================================
# The issue's two programs get the same verdict.
# ===========================================================================

_INLINE = _agent("", (
    _READ
    + '      let goal = if (manifest.trim() == "release") { "release" } '
      'else { "all" }\n'
    + '      let x = emit run("make " + goal)'))

_HELPER = _agent(_MAKE_GOAL, _make("make_goal(manifest.trim())"))


def test_the_inline_if_is_refused_naming_its_condition():
    err = _refuses(_INLINE)
    assert "`run`" in err.message
    assert '`manifest.trim() == "release"`' in err.message


def test_the_same_choice_in_a_helper_fn_is_refused_3840():
    err = _refuses(_HELPER)
    assert "`run`" in err.message
    # the refusal names the condition and the helper it is in
    assert '`m == "release"`' in err.message
    assert "`make_goal`" in err.message
    assert "make_goal()" in err.hint
    # the existing G9 sentence is kept whole; the condition follows the code
    assert ("(G9): the value was chosen by the branch condition "
            '`m == "release"` in `make_goal`') in err.message


def test_both_shapes_get_the_same_verdict_3840():
    inline, helper = _refuses(_INLINE), _refuses(_HELPER)
    assert (inline.code, inline.category) == (helper.code, helper.category)
    assert inline.plain == helper.plain


def test_a_passthrough_helper_is_still_refused_the_control():
    err = _refuses(_agent("fn pass(m: Str) -> Str { return m }\n",
                          _make("pass(manifest.trim())")))
    # a data flow is not described as a branch
    assert "branch condition" not in err.message
    assert err.message.endswith("(G9)")


def test_a_helper_whose_conditions_read_no_untrusted_input_is_admitted():
    # `m` is untrusted and passed in, but no condition reads it and it does
    # not reach the result
    _admits(_agent(
        "fn pick(m: Str, flag: Str) -> Str {\n"
        '  if (flag == "release") { return "release" }\n'
        '  return "all"\n'
        "}\n",
        _READ + '      let n = emit logit(manifest)\n'
        + '      let x = emit run("make " + pick(manifest, "release"))'))


def test_a_helper_branching_on_a_trusted_argument_is_admitted():
    # the condition is computed at the call site from a trusted value
    _admits(_agent(
        "fn pick(flag: Bool) -> Str {\n"
        '  if (flag) { return "release" }\n'
        '  return "all"\n'
        "}\n",
        _READ + '      let n = emit logit(manifest)\n'
        + '      let x = emit run("make " + pick(u == "x"))'))


# ===========================================================================
# The shapes a helper's choice can take.
# ===========================================================================

_HELPER_SHAPES = {
    "if_else_returns": (
        "fn g(m: Str) -> Str {\n"
        '  if (m == "release") { return "release" } else { return "all" }\n'
        "}\n", "g(manifest)", '`m == "release"` in `g`'),
    "assignment_under_the_branch": (
        "fn g(m: Str) -> Str {\n"
        '  var out = "all"\n'
        '  if (m == "release") { out = "release" }\n'
        "  return out\n"
        "}\n", "g(manifest)", '`m == "release"` in `g`'),
    "condition_through_a_predicate_helper": (
        'fn is_rel(m: Str) -> Bool { return m == "release" }\n'
        "fn g(m: Str) -> Str {\n"
        '  if (is_rel(m)) { return "release" }\n'
        '  return "all"\n'
        "}\n", "g(manifest)", "`is_rel(m)` in `g`"),
    "nested_helpers": (
        "fn inner(m: Str) -> Str {\n"
        '  if (m == "release") { return "release" }\n'
        '  return "all"\n'
        "}\n"
        "fn middle(m: Str) -> Str { return inner(m) }\n"
        'fn outer(m: Str) -> Str { return "-" + middle(m) }\n',
        "outer(manifest)", '`m == "release"` in `inner`'),
    "recursion": (
        "fn walk(m: Str, n: Int) -> Str {\n"
        '  if (n == 0) { return "all" }\n'
        '  if (m == "release") { return "release" }\n'
        "  return walk(m, n - 1)\n"
        "}\n", "walk(manifest, 3)", '`m == "release"` in `walk`'),
    "mutual_recursion": (
        "fn ping(m: Str, n: Int) -> Str {\n"
        '  if (n == 0) { return "all" }\n'
        "  return pong(m, n - 1)\n"
        "}\n"
        "fn pong(m: Str, n: Int) -> Str {\n"
        '  if (m == "release") { return "release" }\n'
        "  return ping(m, n - 1)\n"
        "}\n", "ping(manifest, 3)", '`m == "release"` in `pong`'),
    "while_condition": (
        "fn g(m: Str) -> Str {\n"
        "  var i = 0\n"
        '  var out = ""\n'
        "  while (i < m.length()) {\n"
        '    out = out + "a"\n'
        "    i = i + 1\n"
        "  }\n"
        "  return out\n"
        "}\n", "g(manifest)", "the loop condition `i < m.length()` in `g`"),
    "return_inside_a_loop": (
        "fn g(m: Str) -> Str {\n"
        "  var i = 0\n"
        "  while (i < 3) {\n"
        '    if (m == "release") { return "release" }\n'
        "    i = i + 1\n"
        "  }\n"
        '  return "all"\n'
        "}\n", "g(manifest)", '`m == "release"` in `g`'),
    "for_over_an_untrusted_list": (
        "fn g(xs: List[Str]) -> Str {\n"
        '  var out = ""\n'
        '  for (x of xs) { out = out + "a" }\n'
        "  return out\n"
        "}\n", 'g(manifest.split(" "))', "the `for` loop over `xs` in `g`"),
    "break_decides_what_runs_after_it": (
        "fn g(m: Str) -> Str {\n"
        '  var out = "all"\n'
        "  var i = 0\n"
        "  while (i < 3) {\n"
        "    i = i + 1\n"
        '    if (m == "release") { break }\n'
        '    out = "other"\n'
        "  }\n"
        "  return out\n"
        "}\n", "g(manifest)", '`m == "release"` in `g`'),
    "continue_decides_what_runs_after_it": (
        "fn g(m: Str) -> Str {\n"
        '  var out = "all"\n'
        "  var i = 0\n"
        "  while (i < 3) {\n"
        "    i = i + 1\n"
        '    if (m == "release") { continue }\n'
        '    out = "other"\n'
        "  }\n"
        "  return out\n"
        "}\n", "g(manifest)", '`m == "release"` in `g`'),
    "a_lifted_match_arm_block": (
        "fn g(o: Opt[Str], m: Str) -> Str {\n"
        "  return match o {\n"
        "    Some(v) => {\n"
        '      var out = "all"\n'
        '      if (m == "release") { out = "release" }\n'
        "      out\n"
        "    },\n"
        '    None => "none",\n'
        "  }\n"
        '}\n', 'g(Some("k"), manifest)',
        '`m == "release"` in a `match` arm block'),
}


@pytest.mark.parametrize("shape", sorted(_HELPER_SHAPES))
def test_a_helper_choice_is_refused_naming_its_condition_3840(shape):
    helpers, call, named = _HELPER_SHAPES[shape]
    err = _refuses(_agent(helpers, _make(call)))
    assert "`run`" in err.message
    assert named in err.message, err.message


def test_a_try_early_return_taints_the_value_returned_after_it_3840():
    # `try` lowers to a conditional `return`; the Ok value returned after it
    # is reached only when the untrusted check passed
    helpers = (
        "fn parse(m: Str) -> Result[Int, Int] {\n"
        '  if (m == "release") { return Ok(1) }\n'
        "  return Err(0)\n"
        "}\n"
        "fn g(m: Str) -> Result[Str, Int] {\n"
        "  let v = try parse(m)\n"
        '  return Ok("release")\n'
        "}\n")
    err = _refuses(_agent(helpers, (
        _READ + "      let r = g(manifest)\n"
        '      let x = match r { Ok(v) => emit run("make " + v), '
        "Err(e) => 0 }")))
    assert "`run`" in err.message


# ===========================================================================
# No laundering: the choice survives every carrier a value can ride in.
# ===========================================================================

_PICK = (
    "fn pick(m: Str) -> Str {\n"
    '  if (m == "release") { return "release" }\n'
    '  return "all"\n'
    "}\n"
)


def test_no_laundering_through_a_result_3840():
    helpers = (
        "fn g(m: Str) -> Result[Str, Str] {\n"
        '  if (m == "release") { return Ok("release") }\n'
        '  return Err("all")\n'
        "}\n")
    for arm in ('Ok(v) => emit run("make " + v), Err(e) => 0',
                'Ok(v) => 0, Err(e) => emit run("make " + e)'):
        err = _refuses(_agent(helpers, (
            _READ + "      let r = g(manifest)\n"
            f"      let x = match r {{ {arm} }}")))
        assert '`m == "release"` in `g`' in err.message


def test_no_laundering_through_a_record_field_3840():
    helpers = (
        "type Plan = { goal: Str, jobs: Int }\n"
        "fn g(m: Str) -> Plan {\n"
        '  if (m == "release") { return { goal: "release", jobs: 4 } }\n'
        '  return { goal: "all", jobs: 1 }\n'
        "}\n")
    err = _refuses(_agent(helpers, _make("g(manifest).goal")))
    assert '`m == "release"` in `g`' in err.message


def test_no_laundering_through_a_lambda_3840():
    _refuses(_agent("", (
        _READ
        + '      let f = (m: Str) => if (m == "release") { "release" } '
          'else { "all" }\n'
        + '      let x = emit run("make " + f(manifest))')))
    # a closure that CAPTURED the untrusted value and branches on it
    _refuses(_agent("", (
        _READ
        + '      let f = (k: Str) => if (manifest == "release") { "release" } '
          'else { k }\n'
        + '      let x = emit run("make " + f("all"))')))


def test_no_laundering_through_a_higher_order_fn_3840():
    helpers = _PICK + "fn apply(f: (Str) -> Str, m: Str) -> Str { return f(m) }\n"
    _refuses(_agent(helpers, _make("apply(pick, manifest)")))


def test_no_laundering_through_a_fn_reference_3840():
    err = _refuses(_agent(_PICK, (
        _READ + "      let f = pick\n"
        '      let x = emit run("make " + f(manifest))')))
    assert '`m == "release"` in `pick`' in err.message


def test_no_laundering_across_a_service_seam_that_holds_the_sink_3840():
    # the sink is in another component, behind an unannotated operation; the
    # refusal is at the call that hands the untrusted value in, and the chain
    # keeps the condition
    src = (
        _PRELUDE + _PICK
        + "service Build { emission fn build(m: Str) -> Int }\n"
        + "service Ops { emission fn go(u: Str) -> Int }\n"
        + "component Builder provides b: Build {\n"
        + "  provide b {\n"
        + "    fn build(m: Str) {\n"
        + '      let x = emit run("make " + pick(m))\n'
        + "      return 0\n"
        + "    }\n"
        + "  }\n}\n"
        + "component Agent requires b: Build provides ops: Ops {\n"
        + "  provide ops {\n"
        + "    fn go(u: Str) {\n"
        + "      let manifest = emit read_manifest(u)\n"
        + "      let x = emit b.build(manifest)\n"
        + "      return 0\n"
        + "    }\n"
        + "  }\n}\n")
    err = _refuses(src)
    assert "`run`" in err.message
    assert '`m == "release"` in `pick`' in err.hint


# ===========================================================================
# The choice is the same wherever it is written: the statement forms.
# ===========================================================================

def test_an_assignment_under_an_untrusted_if_is_refused_3840():
    err = _refuses(_agent("", (
        _READ + '      var goal: Str = "all"\n'
        '      if (manifest.trim() == "release") { goal = "release" }\n'
        '      let x = emit run("make " + goal)')))
    assert '`manifest.trim() == "release"`' in err.message


def test_an_assignment_under_a_trusted_if_is_admitted():
    _admits(_agent("", (
        _READ + '      let n = emit logit(manifest)\n'
        '      var goal: Str = "all"\n'
        '      if (u == "release") { goal = "release" }\n'
        '      let x = emit run("make " + goal)')))


def _world(set_body: str) -> str:
    """A component whose `set` reads the manifest and runs `set_body` over the
    state world `goal`, and whose `go` runs make with what `goal` holds."""
    return (
        _PRELUDE
        + "service Ops { emission fn set(u: Str) -> Int\n"
        + "  emission fn go(u: Str) -> Int }\n"
        + "component Agent provides ops: Ops {\n"
        + "  let goal = effect Map.new() undo goal.drop()\n"
        + "  provide ops {\n"
        + "    fn set(u: Str) {\n"
        + "      let m = emit read_manifest(u)\n"
        + set_body + "\n"
        + "      return 0\n"
        + "    }\n"
        + "    fn go(u: Str) {\n"
        + '      let g = goal.get("g") ?? "all"\n'
        + '      let x = emit run("make " + g)\n'
        + "      return 0\n"
        + "    }\n"
        + "  }\n}\n")


def test_a_state_write_in_an_if_expression_arm_is_refused_3840():
    err = _refuses(_world(
        '      let z = if (m == "release") '
        '{ goal.insert_if_absent("g", "release") } '
        'else { goal.insert_if_absent("g", "all") }'))
    assert '`m == "release"` in `Agent.set`' in err.message


def test_a_state_write_in_a_match_arm_is_refused_3840():
    err = _refuses(_world(
        "      let o = Some(m)\n"
        '      let z = match o { Some(v) => goal.insert_if_absent("g", "release"), '
        'None => goal.insert_if_absent("g", "all") }'))
    assert "the `match` on `o` in `Agent.set`" in err.message


def test_a_state_write_after_an_untrusted_early_return_is_refused_3840():
    # the write is reached only when the untrusted check went the other way
    _refuses(_world(
        '      if (m == "debug") { return 1 }\n'
        '      effect goal.insert("g", "release") undo goal.remove("g")'))


# ---------------------------------------------------------------------------
# After a conditional `return`: what leaves the body carries the condition, a
# binding that stays inside it does not.
# ---------------------------------------------------------------------------

def test_an_assignment_after_an_untrusted_early_return_is_admitted():
    # `args` is built from trusted input only. The untrusted check decides
    # WHETHER the statements run, which the rule does not track; it does not
    # choose the value of `args`.
    _admits(_agent("", (
        _READ + '      if (manifest == "") { return 0 }\n'
        '      var args: Str = "make"\n'
        '      if (u == "fast") { args = args + " -j4" }\n'
        "      let x = emit run(args)")))


def test_the_let_if_form_after_an_untrusted_early_return_is_admitted():
    # the same program with the choice written as an `if` expression: the two
    # spellings get the same verdict
    _admits(_agent("", (
        _READ + '      if (manifest == "") { return 0 }\n'
        '      let args = if (u == "fast") { "make -j4" } else { "make" }\n'
        "      let x = emit run(args)")))


def test_a_binding_assigned_after_an_early_return_is_refused_once_returned_3840():
    # no laundering through the binding: when it is RETURNED, the return takes
    # the early return's condition
    helpers = (
        "fn g(m: Str) -> Str {\n"
        '  if (m == "release") { return "release" }\n'
        '  var out = "al"\n'
        '  out = out + "l"\n'
        "  return out\n"
        "}\n")
    err = _refuses(_agent(helpers, _make("g(manifest)")))
    assert '`m == "release"` in `g`' in err.message


def test_a_state_write_under_an_untrusted_if_is_refused_3840():
    src = (
        _PRELUDE
        + "service Ops { emission fn set(u: Str) -> Int\n"
        + "  emission fn go(u: Str) -> Int }\n"
        + "component Agent provides ops: Ops {\n"
        + "  let goal = effect Map.new() undo goal.drop()\n"
        + "  provide ops {\n"
        + "    fn set(u: Str) {\n"
        + "      let m = emit read_manifest(u)\n"
        + '      if (m == "release") {\n'
        + '        effect goal.insert("g", "release") undo goal.remove("g")\n'
        + "      }\n"
        + "      return 0\n"
        + "    }\n"
        + "    fn go(u: Str) {\n"
        + '      let g = goal.get("g") ?? "all"\n'
        + '      let x = emit run("make " + g)\n'
        + "      return 0\n"
        + "    }\n"
        + "  }\n}\n")
    err = _refuses(src)
    assert '`m == "release"` in `Agent.set`' in err.message


def test_a_state_read_under_an_untrusted_if_does_not_taint_the_world():
    src = (
        _PRELUDE
        + "service Ops { emission fn set(u: Str) -> Int\n"
        + "  emission fn go(u: Str) -> Int }\n"
        + "component Agent provides ops: Ops {\n"
        + "  let goal = effect Map.new() undo goal.drop()\n"
        + '  effect goal.insert("g", "all") undo goal.remove("g")\n'
        + "  provide ops {\n"
        + "    fn set(u: Str) {\n"
        + "      let m = emit read_manifest(u)\n"
        + '      if (m == "release") {\n'
        + '        let seen = goal.get("g") ?? "none"\n'
        + "        let n = emit logit(seen)\n"
        + "      }\n"
        + "      return 0\n"
        + "    }\n"
        + "    fn go(u: Str) {\n"
        + '      let g = goal.get("g") ?? "all"\n'
        + '      let x = emit run("make " + g)\n'
        + "      return 0\n"
        + "    }\n"
        + "  }\n}\n")
    _admits(src)


def test_a_sink_call_with_clean_arguments_under_an_untrusted_if_is_outside_the_rule():
    # The documented limit (docs/guarantees.md, "Confidentiality and taint"):
    # the rule follows VALUES. A statement that merely runs under a tainted
    # branch is not refused, so this is admitted today. Pinned so that
    # tightening it is a visible decision, not a side effect.
    _admits(_agent("", (
        _READ + '      if (manifest.trim() == "release") {\n'
        '        let x = emit run("make release")\n'
        "      } else {\n"
        '        let y = emit run("make all")\n'
        "      }")))


# ===========================================================================
# Declassification stays as it was.
# ===========================================================================

def test_a_verified_fn_returning_trusted_declassifies_the_choice():
    _admits(_agent(
        "verified fn goal_of(m: Untrusted[Str]) -> Trusted[Str] {\n"
        '  if (m == "release") { return "release" }\n'
        '  return "all"\n'
        "}\n", _make("goal_of(manifest)")))


def test_an_endorse_of_the_helper_result_declassifies_the_choice():
    _admits(_agent(_PICK, (
        _READ + "      let goal = endorse[fs](pick(manifest), "
        'reason = "one of two fixed goals")\n'
        '      let x = emit run("make " + goal)'),
        op="emission endorse[fs] fn go(u: Str) -> Int"))


def test_an_endorse_of_the_condition_inside_the_helper_declassifies_it():
    _admits(_agent(
        "endorse[fs] fn pick(m: Str) -> Str {\n"
        '  if (endorse[fs](m == "release", reason = "a fixed comparison")) '
        '{ return "release" }\n'
        '  return "all"\n'
        "}\n", _make("pick(manifest)")))


def test_an_endorse_of_another_origin_does_not_declassify_the_choice():
    err = _refuses(_agent(_PICK, (
        _READ + "      let goal = endorse[web](pick(manifest), "
        'reason = "wrong origin")\n'
        '      let x = emit run("make " + goal)'),
        op="emission endorse[web] fn go(u: Str) -> Int"))
    assert "`run`" in err.message


# ===========================================================================
# The rule is about the value, so it holds for every origin a value carries.
# ===========================================================================

def test_a_helper_branching_on_a_secret_returns_a_confidential_value_3840():
    src = (
        "extern emission[log] fn logit(m: Str) -> Int = @py { return 0 }\n"
        "fn kind_of(k: Secret[Str]) -> Str {\n"
        '  if (k == "live") { return "live" }\n'
        '  return "test"\n'
        "}\n"
        "service Ops { emission fn go(u: Str) -> Int }\n"
        "component Agent provides ops: Ops {\n"
        "  config { token: Secret[Str] }\n"
        "  provide ops {\n"
        "    fn go(u: Str) {\n"
        "      let n = emit logit(kind_of(config.token))\n"
        "      return 0\n"
        "    }\n"
        "  }\n}\n")
    _refuses(src, "G-SECRET-FLOW")


def _auth(body: str, op: str = "fn check(given: Str) -> Str") -> str:
    return (
        "service Auth { " + op + " }\n"
        "component Gate provides auth: Auth {\n"
        "  config { token: Secret[Str] }\n"
        "  provide auth {\n"
        "    fn check(given: Str) {\n" + body + "\n    }\n"
        "  }\n}\n")


def test_a_return_chosen_by_a_secret_condition_is_a_disclosure_3840():
    # the expression form was always refused; the statement form is the same
    # choice and now gets the same verdict
    expr = _refuses(_auth(
        '      return if (given == config.token) { "ok" } else { "denied" }'),
        "G-SECRET-FLOW")
    stmt = _refuses(_auth(
        '      if (given == config.token) { return "ok" }\n'
        '      return "denied"'), "G-SECRET-FLOW")
    for err in (expr, stmt):
        assert "`given == config.token` in `Gate.check`" in err.message


def test_an_endorsed_secret_comparison_is_admitted():
    _admits(_auth(
        "      let same = endorse[confidential](given == config.token, "
        'reason = "the verdict of an auth check")\n'
        '      if (same) { return "ok" }\n'
        '      return "denied"',
        op="endorse[confidential] fn check(given: Str) -> Str"))

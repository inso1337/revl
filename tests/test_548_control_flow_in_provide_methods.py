"""#548 review items 1 & 2 — `if`/`while`/`for` STATEMENTS in a provide-method
body.

The component-author review (REVL-REVIEW-2026-09-06, summarised in #548) ranked
"no `while`/`for` in provide-method bodies" and "no `if` statement in provide
bodies" its top two walls: a method could compute a value only by nesting
expressions or by sanctioned recursion, and recursion dies on rust/java/wasm.

This slice gives the provide-method grammar the same `if`/`while`/`for`
statements the module-`fn` grammar already has, with one deliberate bound: the
control-flow ARMS are PURE. A teardown-registering step (`effect`/`emit`/
`let-effect`/`await`) inside a branch is refused at lowering, so the
half-emitting-conditional and loop-teardown questions (design note
docs/design/478-component-author-ergonomics.md §Group 3) stay out of scope — the
activation frame still owns every inverse, registered at the method's top level.

The lowered IR is the SAME `if`/`while`/`for` step shape a module `fn` produces,
so each tier's method-body renderer mirrors its own fn-grammar renderer. All six
tiers emit; python/go/rust/java/wasm are compile-checked here (typescript when
its toolchain is present); the cordis-py runtime section executes the methods
and asserts their answers.

wasm now carries `if`/`while`/`for`/`break`/`continue`: item 458 closed the
tracked `for (x of xs)` remainder by re-spelling the fn `_emit_for` List-cursor
memory walk against the method path, so every tier lowers the same IR step shape.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "tests", ROOT / "backends" / "python", ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from _backend_import import backend_emitter  # noqa: E402
from revl import RevlError, compile_source  # noqa: E402

BACKENDS = ["python", "typescript", "go", "java", "rust", "wasm"]


def _emit(source: str, backend: str):
    return backend_emitter(backend).emit(compile_source(source))


# ---------------------------------------------------------------------------
# frontend — realistic drafts compile
# ---------------------------------------------------------------------------

IF_DRAFT = """
service Grader { fn grade(n: Int) -> Str }
component G provides grader: Grader {
  provide grader {
    fn grade(n) {
      var label = `F`
      if (n >= 90) { label = `A` }
      else if (n >= 80) { label = `B` }
      else if (n >= 70) { label = `C` }
      return label
    }
  }
}
"""

WHILE_DRAFT = """
service Summer { fn triangular(n: Int) -> Int }
component S provides summer: Summer {
  provide summer {
    fn triangular(n) {
      var sum = 0
      var i = 1
      while (i <= n) { sum = sum + i; i = i + 1 }
      return sum
    }
  }
}
"""

FOR_DRAFT = """
service Totals { fn positive_sum(xs: List[Int]) -> Int }
component T provides totals: Totals {
  provide totals {
    fn positive_sum(xs) {
      var s = 0
      for (x of xs) { if (x > 0) { s = s + x } }
      return s
    }
  }
}
"""

BREAK_DRAFT = """
service Find { fn first_over(xs: List[Int], bound: Int) -> Int }
component F provides find: Find {
  provide find {
    fn first_over(xs, bound) {
      var found = 0 - 1
      for (x of xs) {
        if (x > bound) { found = x; break }
      }
      return found
    }
  }
}
"""

GUARD_THEN_EMIT_DRAFT = """
service Bus { emission fn publish(topic: Str) }
service Sink { emission[bus] fn accept(msg: Str) }
component Relay requires bus: Bus provides sink: Sink {
  provide sink {
    fn accept(msg) {
      if (msg.length() == 0) { return }
      emit bus.publish(msg)
    }
  }
}
"""

# a `break`/`continue` in a `while` — the loop-control shape every tier carries
# (wasm's method-body `for` is the tracked remainder, so its loop-control proof
# rides a `while`).
WHILE_BREAK_DRAFT = """
service Cap { fn cap_at(n: Int, ceiling: Int) -> Int }
component K provides cap: Cap {
  provide cap {
    fn cap_at(n, ceiling) {
      var acc = 0
      var i = 0
      while (i < n) {
        if (acc >= ceiling) { break }
        if (i % 2 == 0) { i = i + 1; continue }
        acc = acc + i
        i = i + 1
      }
      return acc
    }
  }
}
"""

# item 458 / issue #721: a dispatch written as PLAIN control flow — an
# `if`/`else if`/`else` that returns in every arm, with NO trailing `return`.
# This is the natural migration target away from a ternary chain
# (`n >= 90 ? `A` : n >= 80 ? `B` : …`), which is the exact "ternary-heavy
# dispatch" the harness carried only because the provide-method return checker
# used to demand a top-level trailing `return`. The method grammar now shares
# the module-`fn` terminator analysis (`_definitely_returns`): an `if`/`else`
# whose arms both return terminates the body, so the ternary and the plain
# control flow are interchangeable, byte-agreement holding on every tier.
DISPATCH_DRAFT = """
service Grader { fn grade(n: Int) -> Str }
component D provides grader: Grader {
  provide grader {
    fn grade(n) {
      if (n >= 90) { return `A` }
      else if (n >= 80) { return `B` }
      else if (n >= 70) { return `C` }
      else { return `F` }
    }
  }
}
"""

# item 458 / issue #721: a BARE `emit` STATEMENT inside an `if`/`else` arm — a
# CONDITIONAL CROSSING. The same crossing in value position (`let v = emit …`,
# `x = emit …`, `return emit …`) has always been admitted in a method `if` arm
# and lowers on all six tiers; only the statement spelling was refused, so an
# author who did not want the emission's value either bound one they never read
# or hoisted the crossing into a module `fn` taking an emitting arrow — the
# harness's `maybe_run`/`maybe_ship` shape. The statement spelling is now the
# same `emit` IR step the method's top level produces.
CONDITIONAL_EMIT_DRAFT = """
service Bus { emission fn publish(topic: Str) }
service Sink { emission[bus] fn accept(msg: Str, urgent: Bool) -> Str }
component Relay requires bus: Bus provides sink: Sink {
  provide sink {
    fn accept(msg, urgent) {
      if (msg.length() == 0) { return `empty` }
      if (urgent) { emit bus.publish(msg) }
      else { emit bus.publish(`queued`) }
      return `ok`
    }
  }
}
"""

# the same crossing at the method's TOP level — the pre-458 spelling an author
# had to reach for. Used to prove the nested step renders identically.
TOP_LEVEL_EMIT_DRAFT = """
service Bus { emission fn publish(topic: Str) }
service Sink { emission[bus] fn accept(msg: Str, urgent: Bool) -> Str }
component Relay requires bus: Bus provides sink: Sink {
  provide sink {
    fn accept(msg, urgent) {
      emit bus.publish(msg)
      return `ok`
    }
  }
}
"""

ALL_DRAFTS = {
    "if": IF_DRAFT,
    "while": WHILE_DRAFT,
    "for": FOR_DRAFT,
    "break": BREAK_DRAFT,
    "while_break": WHILE_BREAK_DRAFT,
    "guard_then_emit": GUARD_THEN_EMIT_DRAFT,
    "dispatch": DISPATCH_DRAFT,
    "conditional_emit": CONDITIONAL_EMIT_DRAFT,
}


@pytest.mark.parametrize("name", sorted(ALL_DRAFTS))
def test_realistic_draft_compiles_to_ir(name):
    ir = compile_source(ALL_DRAFTS[name], f"{name}.rvl")
    assert ir.get("components")


def test_method_control_flow_lowers_to_the_fn_grammar_step_shape():
    # the whole reuse argument: a method-body `if`/`while`/`for` is the SAME IR
    # step a module `fn` emits, so the emitters mirror their own fn renderers.
    ir = compile_source(FOR_DRAFT)

    def find(node, step):
        if isinstance(node, dict):
            if node.get("step") == step:
                return node
            for v in node.values():
                r = find(v, step)
                if r is not None:
                    return r
        elif isinstance(node, list):
            for v in node:
                r = find(v, step)
                if r is not None:
                    return r
        return None

    for_step = find(ir["components"][0], "for")
    assert for_step is not None
    assert set(for_step) >= {"bind", "iterable", "body"}
    assert find(for_step, "if") is not None  # nested control flow


# ---------------------------------------------------------------------------
# item 458 / issue #721 — a method whose control flow returns on EVERY path
# needs no trailing `return`, exactly as a module `fn` does. This is what lets a
# ternary-heavy dispatch migrate to plain `if`/`else` control flow.
# ---------------------------------------------------------------------------

def test_dispatch_returns_on_every_path_needs_no_trailing_return():
    # the plain-control-flow dispatch compiles with NO trailing `return`: the
    # `if`/`else if`/`else` returns in every arm, which terminates the method
    # body. It lowers to the ordinary `if` step shape (a nested `if` in the
    # `else`), no fabricated fall-through value.
    ir = compile_source(DISPATCH_DRAFT)
    comp = ir["components"][0]
    provide = next(s for s in comp["body"] if s.get("step") == "provide")
    grade = next(m for m in provide["methods"] if m["name"] == "grade")
    assert grade["body"][-1]["step"] == "if"
    assert grade["body"][-1]["else"] is not None


def test_method_terminator_analysis_matches_the_fn_grammar():
    # PARITY: the identical dispatch shape is accepted in a module `fn` and in a
    # provide method. Before item 458 the `fn` compiled and the method was
    # refused ("body never returns a value"), which is precisely why the harness
    # reached for a ternary in the method position.
    fn_src = """
fn grade(n: Int) -> Str {
  if (n >= 90) { return `A` }
  else if (n >= 80) { return `B` }
  else { return `F` }
}
"""
    method_src = """
service Grader { fn grade(n: Int) -> Str }
component D provides grader: Grader {
  provide grader {
    fn grade(n) {
      if (n >= 90) { return `A` }
      else if (n >= 80) { return `B` }
      else { return `F` }
    }
  }
}
"""
    assert compile_source(fn_src).get("functions")
    assert compile_source(method_src).get("components")


def test_missing_return_when_no_path_returns():
    # no `return` anywhere: the "never returns a value" message (T1), the same
    # the `fn` grammar and the pre-458 method check gave.
    src = """
service S { fn f(n: Int) -> Str }
component C provides s: S {
  provide s { fn f(n) { var r = `x`  r = r } }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "never returns a value" in str(ei.value)


def test_missing_return_when_a_bare_if_can_fall_through():
    # a bare `if` (no `else`) returns on one path only, so control can reach the
    # end — the second, more precise message the `fn` grammar gives, now shared.
    src = """
service S { fn f(n: Int) -> Str }
component C provides s: S {
  provide s { fn f(n) { if (n > 0) { return `pos` } } }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "reach the end of its body without a `return`" in str(ei.value)


def test_for_that_may_run_zero_times_is_not_a_terminator():
    # a `for`/`while` may run zero times, so a trailing loop never terminates the
    # body — matches `_definitely_returns` (rust E0308 / java missing-return).
    src = """
service S { fn f(xs: List[Int]) -> Int }
component C provides s: S {
  provide s { fn f(xs) { for (x of xs) { return x } } }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "reach the end" in str(ei.value)


# ---------------------------------------------------------------------------
# item 458 / issue #721 — a CONDITIONAL CROSSING: a bare `emit` statement inside
# an `if`/`else` arm, lowering to the same `emit` step the method's top level
# produces and rendering identically on all six tiers.
# ---------------------------------------------------------------------------

def _emit_steps(source: str, component: str, method: str) -> list:
    """The lowered body of one provide method."""
    ir = compile_source(source, "x.rvl")
    comp = next(c for c in ir["components"] if c["name"] == component)
    provide = next(s for s in comp["body"] if s.get("step") == "provide")
    return next(m for m in provide["methods"] if m["name"] == method)["body"]


def test_bare_emit_in_an_if_arm_lowers_to_an_emit_step_in_the_arm():
    body = _emit_steps(CONDITIONAL_EMIT_DRAFT, "Relay", "accept")
    guard = body[1]
    assert guard["step"] == "if"
    assert [s["step"] for s in guard["then"]] == ["emit"]
    assert [s["step"] for s in guard["else"]] == ["emit"]
    # nothing was registered: a bare crossing carries no `compensate` slot, which
    # is the ONLY thing an `emit` step puts on the activation frame.
    assert guard["then"][0].get("compensate") is None


def test_the_nested_emit_step_is_the_top_level_emit_step():
    # the whole reuse argument, at the IR: the step the `if` arm carries is the
    # SAME shape the method's top level produces for the same crossing, so every
    # tier's existing method renderer is the reference for the nested one.
    nested = _emit_steps(CONDITIONAL_EMIT_DRAFT, "Relay", "accept")[1]["then"][0]
    top = _emit_steps(TOP_LEVEL_EMIT_DRAFT, "Relay", "accept")[0]
    assert nested == top


@pytest.mark.parametrize("backend", BACKENDS)
def test_conditional_crossing_renders_like_the_top_level_one(backend):
    # per tier: the crossing the `if` arm carries is emitted VERBATIM as the
    # top-level spelling emits it — the same call, the same argument handling
    # (rust's param clone included), only wrapped in the tier's own `if`. A tier
    # that hoisted, dropped or re-spelled the nested crossing fails here. Rust
    # renders a method `if` on one line, so the comparison is by substring.
    def text_of(draft):
        out = _emit(draft, backend)
        return "\n".join(out.values()) if isinstance(out, dict) else out

    top_text = text_of(TOP_LEVEL_EMIT_DRAFT)
    top_crossing = next(
        (ln.strip() for ln in top_text.splitlines()
         if "publish" in ln.lower() and "msg" in ln), None)
    assert top_crossing, f"{backend}: no crossing in the top-level spelling"
    nested_text = text_of(CONDITIONAL_EMIT_DRAFT)
    assert top_crossing in nested_text, (
        f"{backend}: {top_crossing!r} is not emitted inside the conditional")


def test_statement_and_value_spellings_of_a_conditional_crossing_both_compile():
    # the asymmetry item 458 removed. `x = emit …` inside an `if` arm always
    # compiled and lowered on every tier; the statement spelling of the SAME
    # crossing was refused, so an author who did not want the value bound one
    # they never read (or hoisted to a module `fn` — `maybe_ship`).
    tpl = """
service Bus { emission fn publish(topic: Str) -> Str }
service Sink { emission[bus] fn accept(msg: Str, go: Bool) -> Str }
component Relay requires bus: Bus provides sink: Sink {
  provide sink {
    fn accept(msg, go) {
      var out = msg
      if (go) { %s }
      return out
    }
  }
}
"""
    statement = compile_source(tpl % "emit bus.publish(msg)", "x.rvl")
    value = compile_source(tpl % "out = emit bus.publish(msg)", "x.rvl")
    assert statement.get("components") and value.get("components")


# ---------------------------------------------------------------------------
# every tier emits — `for`/`break` included (item 458 closed the wasm remainder)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("name", sorted(ALL_DRAFTS))
def test_all_tiers_emit(backend, name):
    # every tier — wasm included — carries `if`/`while`/`for`/`break`/`continue`.
    out = _emit(ALL_DRAFTS[name], backend)
    assert out  # a non-empty artifact (str for most tiers, dict for wasm)


@pytest.mark.parametrize("backend", BACKENDS)
def test_for_emits_on_every_tier(backend):
    assert _emit(FOR_DRAFT, backend)


def test_wasm_lowers_method_for_to_a_cursor_walk():
    # item 458: the tracked wasm `for` remainder is gone. The method-body loop
    # lowers to the same in-memory List cursor the fn `for` walks: a `$for_ptr`
    # address, a `$for_cnt` count, a `$for_idx` slot index, and the `_SLOT`-
    # strided element load — mirroring backends/wasm/emit.py `_emit_for`.
    from _backend_import import backend_emitter as be  # noqa: PLC0415
    out = be("wasm").emit(compile_source(FOR_DRAFT))
    wat = out["T"] if isinstance(out, dict) else out
    assert "$for_ptr_1" in wat and "$for_cnt_1" in wat and "$for_idx_1" in wat
    # break/continue in a method `for` re-tests at the inner `$cnt` block
    brk = be("wasm").emit(compile_source(BREAK_DRAFT))
    wat_brk = brk["F"] if isinstance(brk, dict) else brk
    assert "$revl_mcnt_1" in wat_brk and "$revl_mbrk_1" in wat_brk


def test_python_emit_is_valid_python():
    for name in ALL_DRAFTS:
        src = _emit(ALL_DRAFTS[name], "python")
        compile(src, f"{name}.py", "exec")  # SyntaxError if the emit is broken


# ---------------------------------------------------------------------------
# refusals — the arms are pure, and the parser's redirects stand
# ---------------------------------------------------------------------------

def test_effect_inside_an_if_arm_registers_where_it_runs():
    # issue #3339, slice 1: a bracket registers where it executes, so an `if`
    # arm carries the SAME `effect` step the method's top level builds. The
    # loop half stays refused (next test).
    src = """
service Cache { fn put(key: Str, value: Str) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn put(key, value) {
      if (key.length() > 0) { effect store.insert(key, value)
        undo   store.remove(key) }
    }
  }
}
"""
    ir = compile_source(src, "x.rvl")
    method = next(m for c in ir["components"] for s in c["body"]
                  if s.get("step") == "provide" for m in s["methods"])
    guard = method["body"][0]
    assert guard["step"] == "if"
    assert [s["step"] for s in guard["then"]] == ["effect"]
    assert guard["then"][0]["inverse"] == "table"


def test_effect_inside_a_loop_body_is_still_refused():
    # a registration per iteration is the next slice of #3339; until then the
    # loop half of the refusal names the loop, not `if`.
    for loop in ("while (key.length() > 5) {", "for (x of [1, 2]) {"):
        src = """
service Cache { fn put(key: Str, value: Str) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn put(key, value) {
      %s effect store.insert(key, value)
        undo   store.remove(key) }
    }
  }
}
""" % loop
        with pytest.raises(RevlError) as ei:
            compile_source(src, "x.rvl")
        text = str(ei.value)
        assert "a teardown-registering step (`effect`/`let-effect`/`await`)" in text
        assert "`while`/`for` body" in text and "`if`/`while`" not in text
        assert "3339-registration-under-control-flow.md" in text


def test_emit_with_compensate_inside_control_flow_is_refused():
    # item 458: a BARE `emit` is admitted in an `if` arm, but `emit ...
    # compensate ...` is not — the compensation is a first-class entry on the
    # activation frame (item 247), drained in teardown Phase 2, so a CONDITIONAL
    # one needs the teardown contract amended.
    src = """
service Bus { emission fn publish(topic: Str)  emission fn retract(topic: Str) }
service Sink { emission[bus] fn accept(msg: Str) }
component Relay requires bus: Bus provides sink: Sink {
  provide sink {
    fn accept(msg) {
      if (msg.length() > 0) { emit bus.publish(msg) compensate bus.retract(msg) }
    }
  }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    text = str(ei.value)
    assert "compensate" in text
    assert "teardown contract" in text


def test_bare_emit_inside_a_loop_body_is_admitted():
    # issue #3340: a bare crossing registers nothing, so a loop does not change
    # what it leaves on the frame. The statement spelling is admitted in a loop
    # exactly as the value spelling always was; the whole matrix (compensated
    # crossings refused, in both spellings) is in test_3340_looped_emit_rule.py.
    src = """
service Log { emission fn write(line: Str) }
service Sink { emission[log] fn dump(lines: List[Str]) }
component C requires log: Log provides sink: Sink {
  provide sink {
    fn dump(lines) {
      for (line of lines) { emit log.write(line) }
    }
  }
}
"""
    body = _emit_steps(src, "C", "dump")
    assert [s["step"] for s in body[0]["body"]] == ["emit"]


def test_emit_inside_an_if_nested_in_a_loop_is_admitted():
    # the same rule read through an `if`: a bare crossing is a crossing wherever
    # it sits.
    src = """
service Log { emission fn write(line: Str) }
service Sink { emission[log] fn dump(lines: List[Str]) }
component C requires log: Log provides sink: Sink {
  provide sink {
    fn dump(lines) {
      for (line of lines) { if (line.length() > 0) { emit log.write(line) } }
    }
  }
}
"""
    body = _emit_steps(src, "C", "dump")
    assert [s["step"] for s in body[0]["body"][0]["then"]] == ["emit"]


def test_emit_with_compensate_inside_a_loop_body_is_refused():
    # a compensation is a first-class entry on the activation frame, so a looped
    # one registers once per iteration: refused (issue #3340, #3339).
    src = """
service Bus { emission fn publish(topic: Str)  emission fn retract(topic: Str) }
service Sink { emission[bus] fn dump(lines: List[Str]) }
component C requires bus: Bus provides sink: Sink {
  provide sink {
    fn dump(lines) {
      for (line of lines) { emit bus.publish(line) compensate bus.retract(line) }
    }
  }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "`while`/`for` body" in str(ei.value)


def test_break_outside_a_loop_is_refused():
    src = """
service S { fn f(n: Int) -> Int }
component C provides s: S {
  provide s { fn f(n) { if (n > 0) { break } return n } }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "break" in str(ei.value)


def test_non_bool_condition_is_refused():
    src = """
service S { fn f(n: Int) -> Int }
component C provides s: S {
  provide s { fn f(n) { if (n) { return 1 } return 0 } }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "Bool" in str(ei.value)


def test_for_over_a_non_list_is_refused():
    src = """
service S { fn f(n: Int) -> Int }
component C provides s: S {
  provide s { fn f(n) { var t = 0; for (x of n) { t = t + x } return t } }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "List" in str(ei.value)


def test_statement_after_top_level_return_is_unreachable():
    src = """
service S { fn f(n: Int) -> Int }
component C provides s: S {
  provide s { fn f(n) { return n
      var x = 1 } }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "unreachable" in str(ei.value)


def test_return_type_is_still_checked_through_control_flow():
    # the F4 return-check pushes into each arm: a Str where the service promises
    # Int is the compile error it always was.
    src = """
service S { fn f(n: Int) -> Int }
component C provides s: S {
  provide s { fn f(n) { if (n > 0) { return `nope` } return 0 } }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "x.rvl")
    assert "Int" in str(ei.value) and "Str" in str(ei.value)


# ---------------------------------------------------------------------------
# per-tier COMPILE validation (tools/validate.py) — skips a tier whose
# toolchain is absent; the CI matrix has them all.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tier", ["python", "typescript", "go", "java", "rust"])
def test_control_flow_component_compiles_on_tier(tier):
    import validate  # noqa: PLC0415

    validator = validate.VALIDATORS[tier]
    reason = validator.unavailable()
    if reason:
        pytest.skip(f"{tier} toolchain unavailable: {reason}")
    src = """
service Cache { fn total(xs: List[Int]) -> Int  fn classify(n: Int) -> Str }
component C provides cache: Cache {
  provide cache {
    fn total(xs) {
      var s = 0
      for (x of xs) { if (x > 0) { s = s + x } }
      return s
    }
    fn classify(n) {
      var r = `small`
      if (n > 100) { r = `big` } else if (n > 10) { r = `mid` }
      return r
    }
  }
}
"""
    out = backend_emitter(tier).emit(compile_source(src))
    (status, detail) = validator.check([("cf", out)])["cf"]
    assert status == "ok", f"{tier} rejected the emit: {detail}"


@pytest.mark.parametrize("tier", ["python", "typescript", "go", "java", "rust"])
def test_conditional_crossing_compiles_on_tier(tier):
    # item 458: the conditional crossing is accepted by each tier's REAL
    # toolchain, not merely by its emitter.
    import validate  # noqa: PLC0415

    validator = validate.VALIDATORS[tier]
    reason = validator.unavailable()
    if reason:
        pytest.skip(f"{tier} toolchain unavailable: {reason}")
    out = backend_emitter(tier).emit(compile_source(CONDITIONAL_EMIT_DRAFT))
    (status, detail) = validator.check([("ce", out)])["ce"]
    assert status == "ok", f"{tier} rejected the emit: {detail}"


def test_wasm_conditional_crossing_validates():
    import validate  # noqa: PLC0415

    validator = validate.VALIDATORS["wasm"]
    reason = validator.unavailable()
    if reason:
        pytest.skip(f"wasm toolchain unavailable: {reason}")
    out = backend_emitter("wasm").emit(compile_source(CONDITIONAL_EMIT_DRAFT))
    assert isinstance(out, dict)
    status, detail = validator.check([("ce", out)])["ce"]
    assert status == "ok", f"wasm rejected the emit: {detail}"


def test_wasm_control_flow_component_validates():
    import validate  # noqa: PLC0415

    validator = validate.VALIDATORS["wasm"]
    reason = validator.unavailable()
    if reason:
        pytest.skip(f"wasm toolchain unavailable: {reason}")
    # `for`/`break` join `if`/`while` now that item 458 lowers method-body `for`.
    for draft in (WHILE_DRAFT, IF_DRAFT, WHILE_BREAK_DRAFT, FOR_DRAFT, BREAK_DRAFT):
        out = backend_emitter("wasm").emit(compile_source(draft))
        assert isinstance(out, dict)
        status, detail = validator.check([("cf", out)])["cf"]
        assert status == "ok", f"wasm rejected the emit: {detail}"


def test_wasm_method_for_runs_on_wasmtime(tmp_path):
    # the strongest proof: a method-body `for` with a `continue` executes on the
    # real substrate and returns the right scalar. It iterates an internal list
    # literal so the export takes only scalar args (wasmtime `--invoke`).
    import shutil  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    if shutil.which("wasmtime") is None:
        pytest.skip("wasmtime not installed")
    src = """
service S { fn f(n: Int) -> Int }
component C provides s: S {
  provide s {
    fn f(n) {
      var total = 0
      for (x of [10, 20, 30, 40]) {
        if (x == 30) { continue }
        total = total + x
      }
      return total + n
    }
  }
}
"""
    out = backend_emitter("wasm").emit(compile_source(src))
    wat = out["C"] if isinstance(out, dict) else out
    path = tmp_path / "c.wat"
    path.write_text(wat)
    proc = subprocess.run(
        ["wasmtime", "--invoke", "provide:s.f", str(path), "5"],
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    # 10 + 20 + 40 (30 skipped by `continue`) + 5
    assert proc.stdout.strip().splitlines()[-1].strip() == "75"


# ---------------------------------------------------------------------------
# cordis-py runtime — the methods RUN and their answers are asserted. Skips
# without the runtime (the `frontend-cordis` CI job installs it).
# ---------------------------------------------------------------------------

_CORDIS = importlib.util.find_spec("cordis") is not None
cordis_only = pytest.mark.skipif(not _CORDIS, reason="cordis-py runtime not installed")


async def _activate(source: str, component: str, key: str):
    """Plug `component`, settle the event loop, and return its provided
    service — the proven `plug` + settle + `reflect.get` shape from
    backends/python/tests/test_router_scenario.py. Runs only in the
    `frontend-cordis` CI job (pytest-asyncio + the runtime); skipped otherwise.
    """
    import asyncio  # noqa: PLC0415
    import types  # noqa: PLC0415

    import runtime as runtime_mod  # noqa: PLC0415
    from cordis import Context  # noqa: PLC0415

    module_src = backend_emitter("python").emit(compile_source(source))
    module = types.ModuleType("cf_exec")
    exec(compile(module_src, "cf_exec.py", "exec"), module.__dict__)
    root = Context()
    runtime_mod.plug(root, getattr(module, component))
    for _ in range(10):
        await asyncio.sleep(0)
    return root.reflect.get(key)


@cordis_only
async def test_runtime_if_grades():
    grader = await _activate(IF_DRAFT, "G", "grader")
    assert grader.grade(95) == "A"
    assert grader.grade(85) == "B"
    assert grader.grade(72) == "C"
    assert grader.grade(50) == "F"


@cordis_only
async def test_runtime_while_triangular():
    summer = await _activate(WHILE_DRAFT, "S", "summer")
    assert summer.triangular(5) == 15
    assert summer.triangular(0) == 0


@cordis_only
async def test_runtime_for_positive_sum():
    totals = await _activate(FOR_DRAFT, "T", "totals")
    assert totals.positive_sum([3, -2, 5, -1, 4]) == 12
    assert totals.positive_sum([]) == 0


@cordis_only
async def test_runtime_break_first_over():
    find = await _activate(BREAK_DRAFT, "F", "find")
    assert find.first_over([1, 2, 9, 4, 10], 5) == 9
    assert find.first_over([1, 2, 3], 5) == -1


@cordis_only
async def test_runtime_while_break_and_continue():
    cap = await _activate(WHILE_BREAK_DRAFT, "K", "cap")

    def reference(n, ceiling):  # the same logic, in python
        acc, i = 0, 0
        while i < n:
            if acc >= ceiling:
                break
            if i % 2 == 0:
                i += 1
                continue
            acc += i
            i += 1
        return acc

    for n, ceiling in ((10, 100), (10, 5), (0, 3), (8, 9)):
        assert cap.cap_at(n, ceiling) == reference(n, ceiling), (n, ceiling)


@cordis_only
async def test_runtime_dispatch_grades():
    # the plain-control-flow dispatch (no trailing return) runs and answers
    # exactly as the ternary/label spellings do.
    grader = await _activate(DISPATCH_DRAFT, "D", "grader")
    assert grader.grade(95) == "A"
    assert grader.grade(85) == "B"
    assert grader.grade(72) == "C"
    assert grader.grade(50) == "F"


@cordis_only
async def test_runtime_conditional_crossing_fires_only_on_the_guard():
    # item 458 / issue #721: the crossing inside the `if` arm runs, and only when
    # the guard holds. The emission is a host extern, so the recorded crossings
    # are observable by wrapping the module's own `extern_emit` seam — the exact
    # call the emitted method makes.
    import types  # noqa: PLC0415

    import runtime as runtime_mod  # noqa: PLC0415
    from cordis import Context  # noqa: PLC0415

    src = """
extern emission fn audit(msg: Str) -> Int = @py { return len(msg) }
service Sink { emission fn accept(msg: Str, urgent: Bool) -> Str }
component Relay provides sink: Sink {
  provide sink {
    fn accept(msg, urgent) {
      if (urgent) { emit audit(msg) }
      return `ok`
    }
  }
}
"""
    import asyncio  # noqa: PLC0415

    module_src = backend_emitter("python").emit(compile_source(src))
    module = types.ModuleType("ce_exec")
    exec(compile(module_src, "ce_exec.py", "exec"), module.__dict__)

    seen: list = []
    original = module._revl_extern_emit

    def recording(ctx, name, fn, args):
        seen.append((name, args))
        return original(ctx, name, fn, args)

    module._revl_extern_emit = recording

    root = Context()
    runtime_mod.plug(root, module.Relay)
    for _ in range(10):
        await asyncio.sleep(0)
    sink = root.reflect.get("sink")

    assert sink.accept("hello", False) == "ok"
    assert seen == []                      # the guard was false: no crossing
    assert sink.accept("hello", True) == "ok"
    assert seen == [("audit", ("hello",))]  # fired exactly once, with the arg


# ---------------------------------------------------------------------------
# item 458 / issue #721 — COMPOUND ASSIGNMENT in a provide-method body.
# ---------------------------------------------------------------------------

COMPOUND_DRAFT = """
service Trail { fn walk(path: Str, n: Int) -> Str }
component T provides trail: Trail {
  provide trail {
    fn walk(path, n) {
      var out = ""
      var i = 0
      while (i < n) {
        out += path
        i += 1
      }
      return out
    }
  }
}
"""

PLAIN_DRAFT = COMPOUND_DRAFT.replace("out += path", "out = out + path") \
                            .replace("i += 1", "i = i + 1")


def test_compound_assignment_is_the_plain_assignment():
    # The method grammar carries `var`, assignment, `if`, `while` and `for`, so
    # a loop that accumulates is ordinary code here — but only the plain
    # spelling parsed, and `out += path` failed as "expected a statement …
    # found 'out'", which reads as though assignment itself were out of bounds.
    # Both spellings lower to ONE `assign` step, so no tier learns a second
    # shape and no emitter had to change.
    assert (_emit_steps(COMPOUND_DRAFT, "T", "walk")
            == _emit_steps(PLAIN_DRAFT, "T", "walk"))


@pytest.mark.parametrize("backend", BACKENDS)
def test_compound_assignment_emits_on_every_tier(backend):
    def text_of(draft):
        out = _emit(draft, backend)
        return "\n".join(out.values()) if isinstance(out, dict) else out

    assert text_of(COMPOUND_DRAFT) == text_of(PLAIN_DRAFT)


@pytest.mark.parametrize("op", ["+=", "-=", "*=", "/=", "%="])
def test_every_compound_operator_parses_in_a_method(op):
    src = """
service Count { fn tick(n: Int) -> Int }
component C provides count: Count {
  provide count {
    fn tick(n) {
      var acc = 10
      acc %s n
      return acc
    }
  }
}
""" % op
    body = _emit_steps(src, "C", "tick")
    assert body[1]["step"] == "assign"
    assert body[1]["value"]["kind"] == "bin"
    assert body[1]["value"]["op"] == op[:-1]


# ---------------------------------------------------------------------------
# item 458 / issue #721 — go refuses the component drop by name.
# ---------------------------------------------------------------------------

DROPPED_COMPONENT_DRAFT = """
service Gate { emission fn claim(tool: Str) -> Str }
service Web { emission fn dispatch(path: Str) -> Str }
fn refused(verdict: Str) -> Str { return "refused: " + verdict }
component Shell requires gate: Gate provides web: Web {
  provide web {
    fn dispatch(path) {
      let claim = emit gate.claim(path)
      if (claim != "ok") {
        return refused(claim)
      }
      return "ok"
    }
  }
}
"""


def test_go_carries_a_component_the_pure_path_would_drop():
    # A module `fn` beside a component with provide methods is the ordinary
    # shape of real revl code — every revl-harness component file is exactly it,
    # and it is what a migrated dispatch looks like once `maybe_run`-style
    # helpers come out and the route calls a plain helper from an `if` arm.
    #
    # go routed any v3 document carrying a top-level declaration to the pure
    # typed-core path, which renders ordinary Go for the declarations and drops
    # every component it routes past. For this draft it answered with 6185 bytes
    # of stdlib preamble and two free functions: no services, no component, no
    # routes, and no error on either side of the fork (issue #721). PR #1317
    # made it refuse by name; issue #1321 carries it instead, on the combined
    # renderer the placement path has used since 141aa7e3d.
    #
    # Both halves have to be in the answer. Rendering the component at the cost
    # of the `fn` the pure path was chosen for would be the same defect pointed
    # the other way.
    emitter = backend_emitter("go")
    ir = compile_source(DROPPED_COMPONENT_DRAFT, "x.rvl")
    out = emitter.emit(ir)
    assert "func refused(verdict string) string {" in out, (
        "the top-level `fn` the pure path was chosen for")
    assert 'Name: "Shell",' in out, "the component the pure path was dropping"
    assert "func (revlSelf *Shell_web) Dispatch(path string) string {" in out
    assert "revlSelf.gate.Claim(path)" in out, "the route's crossing"
    assert "func LoadShell(" in out, "and something that can boot it"
    assert "return refused(claim)" in out, (
        "the `if` arm calls the module helper from inside the method body, "
        "the crossing between the two halves this fork used to make impossible")


def test_the_carried_module_brings_the_preamble_its_component_needs():
    # Carrying the component is only half of it: the module has to BUILD.
    #
    # `tests/fixtures/emit_java_corpus/comp_multi_effect.rvl` is a `fn` beside a
    # component whose provide method writes `emit bus.send(…) compensate
    # bus.retract(…)`, which lowers to a `RevlFrame` teardown accumulator. The
    # live stc-go path in `_emit` appends that preamble (and the `time` / `os` /
    # `strconv` imports `runCompensationPhase` reads its budget from) when
    # `_COMP_NEEDS_TEARDOWN` is set; the combined renderer did neither, because
    # until issue #1321 only `emit_placement` reached it and its own callers had
    # not hit the case. `go build` over the carried corpus said so: 56 of 123
    # modules failed, 40 of them on `undefined: newRevlFrame` alone.
    #
    # A compile error is loud, unlike the drop this issue is about, but a tier
    # that answers with Go that does not build has not carried anything.
    emitter = backend_emitter("go")
    doc = ROOT / "tests" / "fixtures" / "emit_java_corpus" / "comp_multi_effect.rvl"
    ir = compile_source(doc.read_text(encoding="utf-8"))
    out = emitter.emit(ir)
    assert 'Name: "Relay",' in out, "the component is carried"
    assert "func origin() int64 {" in out, "beside the `fn` that routed it"
    assert "_revlFrame := newRevlFrame()" in out, "the method opens a frame"
    assert "func newRevlFrame() *RevlFrame {" in out, (
        "...and the module has to DEFINE it: the combined renderer used to "
        "emit the call site with no preamble behind it")
    for module in ('"time"', '"os"', '"strconv"'):
        assert "\t%s\n" % module in out, (
            "runCompensationPhase reads its budget from %s" % module)


def test_go_still_carries_the_same_component_without_the_top_level_fn():
    # The boundary: the fork was about the ROUTING, not about the control
    # flow. Drop the module `fn` and the identical component lowers on the live
    # stc-go path, if-chain and crossing intact.
    emitter = backend_emitter("go")
    source = DROPPED_COMPONENT_DRAFT \
        .replace('fn refused(verdict: Str) -> Str { return "refused: " + verdict }\n', "") \
        .replace("return refused(claim)", "return claim")
    out = emitter.emit(compile_source(source, "x.rvl"))
    assert "func (revlSelf *Shell_web) Dispatch(path string) string {" in out
    assert "revlSelf.gate.Claim(path)" in out


def test_go_still_routes_past_a_component_with_nothing_to_drop():
    # The other boundary: a component with no activation body and no provide
    # method loses nothing when it is routed past, so the pure path still takes
    # it silently and the record/pure-fn corpus cases are untouched.
    emitter = backend_emitter("go")
    out = emitter.emit(compile_source(
        "fn f() -> Int { return 1 }\ncomponent C { }\n", "x.rvl"))
    assert "func f() int64 {" in out


def test_the_component_drop_census_reports_zero_silent_drops():
    # tools/go_component_drop_census.py is the reproducible half of the #721
    # finding: it reads the routing predicate off the go emitter, calls the
    # emitter, and counts the documents that come back as Go with a declared
    # component's name absent. At PR #1317's base (3fbb03ccb) it reported 126
    # such documents tree-wide. The count is zero either way now: #1317 by
    # refusing, #1321 by carrying. A regression that reintroduces the
    # silent path shows up here as a non-zero SILENT count rather than as a
    # quietly emptier artifact.
    #
    # The walk is the whole tree and takes minutes, so this case runs the
    # census predicate over one document: the corpus fixture the migration
    # added, which is routed past an observable component and was silent before
    # either change.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "go_drop_census", ROOT / "tools" / "go_component_drop_census.py")
    census = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(census)

    doc = ROOT / "tests" / "fixtures" / "emit_py_corpus" / "services_control_flow.rvl"
    ir = compile_source(doc.read_text(encoding="utf-8"))
    assert any(census._observable(comp) for comp in ir["components"]), (
        "the fixture must declare a component worth not dropping, or this "
        "case proves nothing"
    )
    out = backend_emitter("go").emit(ir)
    missing = [comp["name"] for comp in ir["components"]
               if comp["name"] not in out]
    assert not missing, (
        "the census counts exactly this: go returned Go source with %r absent "
        "and raised nothing" % (missing,))

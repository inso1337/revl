"""A `lifecycle test` body admits pure statements - issue #3450.

Before the fix a lifecycle body read only its own statements, so
`let y = f(x) + 1` after a `call` was refused ("expected `call` after
`let y =`") and so were `var`, `if` and `for`. syntax-2.0 §7.1 now admits the
pure statement set next to the lifecycle statements:

  * a `let` whose right side begins with `call` stays the lifecycle binding;
    any other statement is pure and lowers as it does in a plain `test`, in
    the same scope, so pure code reads a `call` binding and a later `call`
    reads a pure binding;
  * a lifecycle statement nested in a pure block (`if`, `for`, `while`) is
    refused by name, and so is `return` anywhere in the body, both with the
    code `TEST_FORM`;
  * py and ts render a pure step in the async driver; go, rust and java
    refuse it by name;
  * the self-host gate (`selfhost/lower.rvl`) lowers the same steps to the
    same IR and refuses the same programs with the same sentence.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402
from revl import diagnostics  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "emit_py_corpus" / "lifecycle_pure_steps.rvl"

PAIR = """service Counter {
  emission[mem] fn bump(by: Int) -> Int
}

component Box provides counter: Counter {
  let store = effect Map.new() undo store.drop()
  provide counter {
    fn bump(by) { return by + 1 }
  }
}

fn twice(x: Int) -> Int { return x * 2 }
"""


def _lifecycle(body: str) -> str:
    return PAIR + 'lifecycle test "t" {\n' + body + "\n}\n"


ACCEPTANCE = _lifecycle("""  load Box
  let x = call counter.bump(1)
  let y = twice(x) + 1
  assert y == 5
  unload Box""")


def _steps(src: str) -> list:
    return compile_source(src, "t.rvl")["tests"][0]["body"]


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "t.rvl")
    return excinfo.value


# ------------------------------------------------------------ the reference

def test_a_pure_let_after_a_call_compiles_and_an_assert_reads_it():
    """The issue's acceptance: `let y = f(x) + 1` after a `call` compiles in a
    lifecycle test and `assert y == ...` reads it."""
    steps = _steps(ACCEPTANCE)
    assert [s["step"] for s in steps] == ["load", "call", "let", "assert", "unload"]
    pure = steps[2]
    assert pure["name"] == "y"
    assert pure["value"]["kind"] == "bin" and pure["value"]["operands"] == "Int"
    assert steps[3]["expr"]["left"] == {"kind": "var", "name": "y"}


def test_a_call_binding_still_lowers_to_a_call_step_with_its_bind():
    steps = _steps(ACCEPTANCE)
    assert steps[1]["step"] == "call"
    assert steps[1]["bind"] == "x"
    assert steps[1]["key"] == "counter" and steps[1]["method"] == "bump"


def test_a_later_call_reads_a_pure_binding_and_pure_code_reads_a_call_binding():
    steps = _steps(_lifecycle("""  load Box
  let a = call counter.bump(1)
  let next = a * 10
  let b = call counter.bump(next)
  assert b == 21"""))
    assert [s["step"] for s in steps] == ["load", "call", "let", "call", "assert"]
    # `a` is typed by the operation's declared return, as a pure binding is
    assert steps[2]["value"]["operands"] == "Int"
    assert steps[3]["args"] == [{"kind": "var", "name": "next"}]


def test_var_for_and_if_run_between_two_calls():
    steps = _steps(_lifecycle("""  load Box
  let a = call counter.bump(1)
  var total = 0
  for (i of [1, 2, 3]) { total = total + i }
  if (total > a) { total = total + 1 }
  let b = call counter.bump(total)
  assert b == 8"""))
    assert [s["step"] for s in steps] == [
        "load", "call", "let", "for", "if", "call", "assert"]
    assert steps[2]["mutable"] is True


def test_a_pure_binding_and_a_call_binding_share_one_namespace():
    refused = _refusal(_lifecycle("""  load Box
  let a = 1
  let a = call counter.bump(1)"""))
    assert "`a` is already declared in this lifecycle test" in refused.message


def test_a_static_list_index_out_of_range_is_refused_as_in_a_plain_test():
    plain = _refusal(PAIR + 'test "p" {\n  let xs = [1, 2]\n  assert xs[5] == 1\n}\n')
    lifecycle = _refusal(_lifecycle("""  load Box
  let xs = [1, 2]
  let v = xs[5]
  unload Box"""))
    assert plain.code == lifecycle.code == "T1", (plain, lifecycle)
    assert "index 5 is out of range for a 2-element `List`" in str(lifecycle)


def test_a_local_named_call_is_a_pure_let_not_a_call_step():
    steps = _steps(_lifecycle("""  load Box
  let call = 1
  let z = call + 1
  assert z == 2
  unload Box"""))
    assert [s["step"] for s in steps].count("call") == 0, steps


def test_var_bound_to_a_call_keeps_its_refusal():
    refused = _refusal(_lifecycle("""  load Box
  var a = call counter.bump(1)"""))
    assert "`var` has no meaning in a lifecycle test" in refused.message


@pytest.mark.parametrize("body,message", [
    ("  if (true) { load Box }",
     "`load` is only allowed at the top level of a `lifecycle test` body"),
    ("  load Box\n  for (i of [1]) { call counter.bump(i) }",
     "`call` is only allowed at the top level of a `lifecycle test` body"),
    ("  load Box\n  while (false) { assert no_residue }",
     "`assert no_residue` is only allowed at the top level of a `lifecycle test` body"),
    ("  load Box\n  if (true) { let q = call counter.bump(1) }",
     "`let q = call` is only allowed at the top level of a `lifecycle test` body"),
], ids=["load-in-if", "call-in-for", "residue-in-while", "let-call-in-if"])
def test_a_lifecycle_statement_inside_a_pure_block_is_refused_by_name(body, message):
    refused = _refusal(_lifecycle(body))
    assert refused.message == message
    assert refused.code == "TEST_FORM"
    assert refused.plain and "top level of a `lifecycle test` body" in refused.plain


@pytest.mark.parametrize("body", [
    "  load Box\n  return",
    "  load Box\n  if (true) { return }",
    "  load Box\n  let a = call counter.bump(1)\n  return a",
], ids=["top-level", "nested", "with-value"])
def test_return_in_a_lifecycle_body_is_refused(body):
    refused = _refusal(_lifecycle(body))
    assert refused.message == "a `lifecycle test` body has no `return`"
    assert refused.code == "TEST_FORM"
    assert refused.plain == ("A `lifecycle test` body has no `return`: delete it, "
                             "or move the computation into a `fn`.")


def test_a_lifecycle_statement_nested_in_a_plain_test_is_refused_by_name():
    """`_reject_lifecycle_stmt_here` used to run only on a plain test's own
    statements, so `load` inside an `if` there fell through to an expression
    parse error. It now runs on every statement nested in a test body."""
    refused = _refusal(PAIR + 'test "t" {\n  if (true) {\n    load Box\n  }\n}\n')
    assert refused.message == "`load` is only allowed in a `lifecycle test` body"
    assert refused.code == "TEST_FORM"


def test_the_refusal_code_is_one_revl_explain_answers_for():
    record = diagnostics.explain("TEST_FORM")
    assert record["ok"], record
    assert record["category"] == "usage"
    assert "top level of a `lifecycle test`" in record["fix"]


def test_the_syntax_reference_no_longer_says_pure_statements_are_refused():
    text = (ROOT / "docs" / "syntax-2.0.md").read_text(encoding="utf-8")
    assert "*not* admitted in a lifecycle body" not in text
    assert "A lifecycle body also admits `stmt`" in text


# --------------------------------------------------------------- the tiers

def _emitter(tier: str):
    spec = importlib.util.spec_from_file_location(
        f"emit_3450_{tier}", ROOT / "backends" / tier / "emit.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "backends" / tier))
    spec.loader.exec_module(module)
    return module


def test_the_py_driver_renders_a_pure_step_between_two_awaited_calls():
    source = _emitter("python").emit(compile_source(ACCEPTANCE, "t.rvl"))
    call = source.index("            x = await _revl_call(")
    pure = source.index("            y = (_bi if _REVL_I64_MIN <= (_bi := twice(x) + 1)")
    # the assert is anchored on its source text, not on its full rendering,
    # which carries positions and operand values
    assert call < pure
    source.index("assert y == 5", pure)   # the assert follows the pure step


def test_the_ts_driver_renders_a_pure_step_at_the_driver_depth():
    source = _emitter("typescript").emit(compile_source(ACCEPTANCE, "t.rvl"))
    assert "\n    const y = revlI64(twice(x) + 1n)\n" in source


@pytest.mark.parametrize("tier,name", [
    ("go", "go"), ("rust", "rust"), ("java", "cordis4j")])
def test_a_tier_without_a_pure_step_renderer_refuses_it_by_name(tier, name):
    module = _emitter(tier)
    with pytest.raises(module.EmitError) as excinfo:
        module.emit(compile_source(ACCEPTANCE, "t.rvl"))
    message = str(excinfo.value)
    assert "a pure `let` statement in a lifecycle test body is not lowerable" in message
    assert f"on the {name} tier" in message


@pytest.mark.parametrize("tier,name", [
    ("go", "go"), ("rust", "rust"), ("java", "cordis4j")])
def test_the_tier_refusal_document_is_refused_by_name(tier, name):
    """The line-coverage gate drives the reference over
    `tests/fixtures/emit_<tier>_refusals/lifecycle_pure_step.rvl`; this is the
    assertion on the refusal's text it leaves to the tier."""
    module = _emitter(tier)
    path = ROOT / "tests" / "fixtures" / f"emit_{tier}_refusals" / "lifecycle_pure_step.rvl"
    with pytest.raises(module.EmitError) as excinfo:
        module.emit(compile_source(path.read_text(encoding="utf-8"), str(path)))
    assert (f"a pure `let` statement in a lifecycle test body is not lowerable "
            f"on the {name} tier yet") in str(excinfo.value)
    assert excinfo.value.code == "TIER_REFUSED"


@pytest.mark.parametrize("tier", ["go", "rust", "java"])
def test_the_gate_reports_the_tier_refusal_as_tier_refused(tier):
    """`revl.gate.compile_to` answers a tier limit as `TIER_REFUSED`, not as a
    compile refusal: the document is admitted, the tier cannot render it."""
    from revl import gate
    result = gate.compile_to(ACCEPTANCE, tier)
    assert result.output is None
    assert result.verdict.code == "TIER_REFUSED"
    assert "a pure `let` statement in a lifecycle test body" in result.verdict.message


def _cordis_python() -> str | None:
    if importlib.util.find_spec("cordis") is not None:
        return sys.executable
    venv = ROOT / "backends" / "python" / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else None


def _revl_test(python: str, *args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([python, "-m", "revl", "test", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=900)


def _broken(tmp_path: Path) -> Path:
    path = tmp_path / "broken.rvl"
    path.write_text(FIXTURE.read_text(encoding="utf-8").replace(
        "assert total == 11", "assert total == 12"), encoding="utf-8")
    return path


@pytest.mark.skipif(_cordis_python() is None, reason="cordis-py runtime not installed")
def test_py_runs_a_lifecycle_test_with_pure_statements(tmp_path):
    python = _cordis_python()
    passed = _revl_test(python, str(FIXTURE))
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "[py] pass: 1 test(s) passed" in passed.stdout
    # non-vacuity: an assert over a pure binding that does not hold fails
    failed = _revl_test(python, str(_broken(tmp_path)))
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert "[py] fail:" in failed.stdout + failed.stderr


CLOSURE = _lifecycle("""  load Box
  let k = 2
  let f = (v: Int) => v + k
  let x = call counter.bump(f(1))
  assert x == 4
  unload Box""")


@pytest.mark.skipif(_cordis_python() is None, reason="cordis-py runtime not installed")
@pytest.mark.parametrize("expected,ok", [("4", True), ("5", False)], ids=["holds", "fails"])
def test_mock_world_runs_a_closure_over_a_pure_binding(tmp_path, expected, ok):
    """`--mock-requires` runs a pure step in the test's bindings. A closure it
    defines reads `k` through its globals, so the bindings must be in them."""
    path = tmp_path / "closure.rvl"
    path.write_text(CLOSURE.replace("assert x == 4", f"assert x == {expected}"),
                    encoding="utf-8")
    run = _revl_test(_cordis_python(), "--mock-requires", str(path))
    out = run.stdout + run.stderr
    assert "NameError" not in out
    assert (run.returncode == 0) is ok, out


@pytest.mark.skipif(
    not (ROOT / "backends" / "typescript" / "node_modules" / ".bin" / "vitest").exists()
    or shutil.which("node") is None,
    reason="vitest not installed in backends/typescript")
def test_ts_runs_a_lifecycle_test_with_pure_statements(tmp_path):
    passed = _revl_test(sys.executable, "--backend", "ts", str(FIXTURE))
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "[ts] pass: vitest: 1 test(s) passed" in passed.stdout
    failed = _revl_test(sys.executable, "--backend", "ts", str(_broken(tmp_path)))
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert "[ts] fail:" in failed.stdout + failed.stderr


# ---------------------------------------------------------- the self-host

def _selfhost() -> dict:
    ir = compiled_ir(ROOT / "selfhost" / "lower.rvl")
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_lower_3450", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_lower.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def selfhost():
    return _selfhost()


ARITH_ON_A_CALL_BINDING = _lifecycle("""  load Box
  let a = call counter.bump(1)
  let z = a + 1
  let o = Some(a)
  let v = match o { Some(n) => n * 2, None => 0 }
  assert z == 3
  assert v == 4""")


@pytest.mark.parametrize("src", [
    FIXTURE.read_text(encoding="utf-8"), ACCEPTANCE, ARITH_ON_A_CALL_BINDING],
    ids=["fixture", "acceptance", "typed-call-binding"])
def test_the_selfhost_lowers_the_pure_steps_to_the_reference_ir(selfhost, src):
    """`lir_life_step` used to answer `life_fail` for a pure statement, which
    stopped `lir_life_steps` there: the native body was silently cut short at
    the first pure statement. A `call` binding also carried no type, so pure
    arithmetic over it lost the reference's `operands` stamp."""
    want = compile_source(src, "doc.rvl")["tests"]
    assert selfhost["admit_src"](src) == ""
    got = json.loads(selfhost["lower_to_ir_at"](src, "doc.rvl"))["tests"]
    assert got == want


# The pure statements of a lifecycle body go through the gate's binding and
# type rules, with the `let x = call` bindings in scope, so the gate refuses
# what the reference refuses there (and what it refuses in a plain test).
GATE_PARITY = {
    "undeclared-name": "  load Box\n  let y = zz + 1",
    "undeclared-fn": "  load Box\n  let y = nosuch(1)",
    "type-mismatch": '  load Box\n  let y: Int = "s"',
    "duplicate-let": "  load Box\n  let y = 1\n  let y = 2",
    "reassign-let": "  load Box\n  let y = 1\n  y = 2",
    "top-level-break": "  load Box\n  break",
    "component-state": "  load Box\n  let s = store",
    "let-after-call-binding": "  load Box\n  let x = call counter.bump(1)\n  let x = x + 1",
    "call-binding-after-let": "  load Box\n  let x = 1\n  let x = call counter.bump(1)",
    "duplicate-call-binding": ("  load Box\n  let x = call counter.bump(1)\n"
                               "  let x = call counter.bump(2)"),
    "call-argument-undeclared": "  load Box\n  call counter.bump(zz)",
    "call-argument-type": '  load Box\n  call counter.bump("s")',
    "call-arity": "  load Box\n  call counter.bump(1, 2)",
    "unknown-operation": "  load Box\n  call counter.nope(1)",
    "assert-undeclared": "  load Box\n  assert zz == 1",
    "unknown-assertion": "  load Box\n  assert zz",
    "string-call-binding": "  load Box\n  let x = call counter.bump(1)\n  let s = x + \"a\"",
}


@pytest.mark.parametrize("body", list(GATE_PARITY.values()), ids=list(GATE_PARITY))
def test_the_selfhost_gate_refuses_a_pure_statement_the_reference_refuses(selfhost, body):
    src = _lifecycle(body)
    refused = _refusal(src)
    verdict = selfhost["admit_src"](src)
    assert verdict != "", f"the gate admits what the reference refuses: {refused.message}"
    assert verdict.split("|", 1)[1] == refused.message


@pytest.mark.parametrize("body", [
    "  load Box\n  let x = call counter.bump(1)\n  let y = x + 1\n  assert y == 3",
    "  load Box\n  let k = 2\n  let f = (v: Int) => v + k\n  assert f(1) == 3",
    "  load Box\n  if (true) { let q = 1 }\n  let q = 2\n  assert q == 2",
    "  load Box\n  let y = 2\n  let x = call counter.bump(y + 1)\n  assert x == 4",
    "  load Box\n  let call = 1\n  let z = call + 1\n  assert z == 2",
], ids=["call-binding-read", "closure", "sibling-block-name", "argument-reads-let",
        "local-named-call"])
def test_the_selfhost_gate_admits_what_the_reference_admits(selfhost, body):
    src = _lifecycle(body)
    compile_source(src, "t.rvl")
    assert selfhost["admit_src"](src) == ""


@pytest.mark.parametrize("body", [
    "  if (true) { load Box }",
    "  load Box\n  for (i of [1]) { call counter.bump(i) }",
    "  load Box\n  while (false) { assert no_residue }",
    "  load Box\n  if (true) { var q = call counter.bump(1) }",
    "  load Box\n  return",
    "  load Box\n  if (true) { return }",
], ids=["load-in-if", "call-in-for", "residue-in-while", "var-call-in-if",
        "return", "nested-return"])
def test_the_selfhost_gate_refuses_with_the_reference_sentence(selfhost, body):
    src = _lifecycle(body)
    refused = _refusal(src)
    assert selfhost["admit_src"](src) == "BAD|" + refused.message

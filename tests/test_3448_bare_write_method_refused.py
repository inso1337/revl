"""Issue #3448: `xs.push(x)` on a `var` list compiled and did nothing.

`push`/`set`/`remove` are PERSISTENT stdlib methods: each returns a NEW
container and leaves the receiver untouched (ownership._WRITE_METHODS). Used as
a bare statement the returned value is discarded, so on every tier the call was
accepted and changed nothing \u2014 py emitted `(xs + [1])`, ts `;[...xs, 1n]`, go
`_ = revlListPush(xs, 1)`, rust `let _ = xs.revl_push(1)` \u2014 and the failure
showed up far from its cause as an empty list.

Now the frontend refuses a bare write-method statement in `_lower_pure_stmt`
(fn/test bodies) and in the component pure-statement path, with a message naming
the method and the rebind spelling (`xs = xs.push(...)`). The lowered node is
kind "builtin" only when the checker PROVED the receiver is a List/Map, so a
host-object `.push` keeps its own meaning (an opaque receiver is still refused
by `builtin_check` as HOST-METHOD, t24 unchanged). A frontend refusal fires
before any emit, so the answer is identical on every tier by construction; the
accepted rebind spelling emits on all six tiers and the issue's program then
passes.

Checked here:
  * the issue's exact repro is refused, naming `push` and the spelling;
  * bare `set`/`remove` statements are refused the same way, in fn AND test
    bodies, for plain-var and index receivers;
  * the rebind spelling `xs = xs.push(1)` compiles, runs (`build() == 2`) and
    emits on all six tiers;
  * `push` in value position (`return xs.push(1)`, `let ys = xs.push(1)`) and
    non-write bare builtins (`xs.length()`) still compile;
  * an opaque receiver's `.push` keeps the HOST-METHOD diagnostic, not G6.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files  # noqa: E402
from revl.compiler import compile_source  # noqa: E402
from revl.placement import backend_emit_module  # noqa: E402

#: the issue's exact repro
REPRO = """\
fn build() -> Int {
  var xs: List[Int] = []
  xs.push(1)
  xs.push(2)
  return xs.length()
}

test "push: appends" {
  assert build() == 2
}
"""

#: the accepted spelling: rebind the receiver
REBOUND = """\
fn build() -> Int {
  var xs: List[Int] = []
  xs = xs.push(1)
  xs = xs.push(2)
  return xs.length()
}

test "push: appends" {
  assert build() == 2
}
"""


def test_issue_repro_is_refused_naming_push_and_the_spelling():
    with pytest.raises(RevlError) as excinfo:
        compile_source(REPRO, "push_tests.rvl")
    err = excinfo.value
    assert "`push`" in err.message
    assert "does nothing" in err.message
    assert "#3448" in err.message
    assert "xs = xs.push(...)" in (err.hint or "")
    assert err.code == "G6"
    assert err.line == 3  # the first `xs.push(1)` line


@pytest.mark.parametrize("src,method,spelling", [
    ('fn f(m: Map[Str, Int]) { m.set("a", 1) }', "set", "m = m.set(...)"),
    ('fn f(m: Map[Str, Int]) { m.remove("a") }', "remove", "m = m.remove(...)"),
    ('fn f(xs: List[Int]) { xs.push(1) }', "push", "xs = xs.push(...)"),
])
def test_bare_write_method_in_a_fn_body_is_refused(src, method, spelling):
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "m.rvl")
    err = excinfo.value
    assert f"`{method}`" in err.message
    assert spelling in (err.hint or "")
    assert err.code == "G6"


def test_bare_write_method_in_a_test_body_is_refused():
    src = 'test "t" { var xs: List[Int] = []; xs.push(1) }'
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "m.rvl")
    assert "`push`" in excinfo.value.message
    assert excinfo.value.code == "G6"


def test_non_var_receiver_gets_the_let_spelling():
    src = 'fn f(xs: List[List[Int]]) { xs[0].push(1) }'
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "m.rvl")
    err = excinfo.value
    assert "`push`" in err.message
    assert "let ys = <receiver>.push(...)" in (err.hint or "")


def _exec_python(ir: dict):
    spec = importlib.util.spec_from_file_location(
        "pyemit_3448", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "rebound.py", "exec"), namespace)
    finally:
        if previous is not None:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


def test_rebound_spelling_compiles_runs_and_emits_on_every_tier(tmp_path):
    main = tmp_path / "rebound.rvl"
    main.write_text(REBOUND, encoding="utf-8")
    ir = compile_files([str(main)])
    # the issue's acceptance: the program PASSES (build() == 2) on the py tier
    assert _exec_python(ir)["build"]() == 2
    # and the accepted spelling emits on every tier (the refusal itself is a
    # frontend refusal, so it is tier-independent by construction)
    for tier in ("python", "typescript", "rust", "java", "go", "wasm"):
        out = backend_emit_module(tier).emit(ir)
        out = "\n".join(out.values()) if isinstance(out, dict) else str(out)
        assert out, f"{tier} produced no output"


def test_push_in_value_position_still_compiles():
    compile_source("fn g(xs: List[Int]) -> List[Int] { return xs.push(1) }", "m.rvl")
    compile_source(
        "fn h(xs: List[Int]) -> Int { let ys = xs.push(1); return ys.length() }",
        "m.rvl")
    # a bare NON-write builtin statement is pointless but legal
    compile_source("fn f(xs: List[Int]) -> Int { xs.length(); return 0 }", "m.rvl")


def test_opaque_receiver_push_keeps_the_host_method_diagnostic():
    # t24's twin for push: an extern whose return carries no type must still be
    # refused as HOST-METHOD by the checker, not swallowed by the G6 refusal
    src = ('extern pure fn open_pool(name: Str) = @py { return object() }\n'
           'fn f() { let pool = open_pool("pg://"); pool.push("k") }\n')
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "t24.rvl")
    assert excinfo.value.code == "HOST-METHOD"

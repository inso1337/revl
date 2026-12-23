"""`defer <call>` in a test body runs the call when the test ends (issue #3461,
the per-test half of it).

A test that starts a resource had no way to be sure to stop it: a stop written
after the asserts was skipped when one of them failed. `defer stop(id)` at the
top of a `test` or `lifecycle test` body now runs `stop(id)` when the body
ends, whether it passed, failed or raised. Several run last first, every one
runs even when an earlier one raised, and a `defer` the body never reached
does not run. A deferred call that raises fails a passing test; after a
failure its text follows the failure's.

`defer` is a contextual word. Anywhere else it is refused with the code
`TEST_FORM`: in a `fn` (kind `defer-outside`), inside a block of a test
(`defer-nested`), or over an operand that is not a call (`defer-shape`). The
deferred call goes through the same G4 refusals as the rest of the test body,
so an `acquire` or `deferred` extern behind `defer` is refused as it is behind
`let`. py and ts run it; go, rust, java and wasm say by name that they do not
(`TIER_REFUSED`).

The self-host halves are held here too: the gate admits and refuses as the
reference does, `lower_to_ir` lowers the same `defer` steps, and the self-host
py and ts emitters render them byte for byte.
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from _backend_import import backend_emitter  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402
from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.test import _ANSI, run_py, run_ts  # noqa: E402

needs_cordis = pytest.mark.skipif(importlib.util.find_spec("cordis") is None,
                                  reason="the cordis-py runtime is not installed")

# the issue comment's repro, with the `defer` it asked for
REPRO = """\
extern pure fn start() -> Int = @py { return 1 } = @ts { return 1n }
extern pure fn stop(id: Int) -> Int = @py { print("stopped", id); return 0 } = @ts { console.log("stopped", id); return 0n }
test "cleanup" {
  let id = start()
  defer stop(id)
  assert id == 2
}
"""

BOOM = ("extern pure fn boom(s: Str) -> Int = @py { raise RuntimeError(s) } "
        "= @ts { throw new Error(s) }\n")

# two deferred calls that both raise after a passing body: both run, last first
LIFO = BOOM + """\
test "lifo" {
  defer boom("first")
  defer boom("second")
  assert 1 == 1
}
"""

AFTER_FAILURE = BOOM + """\
test "after failure" {
  defer boom("cleanup")
  assert 1 == 2
}
"""

# a bare `return` ends the body early: the deferred calls still run, last first
EARLY_RETURN = """\
extern pure fn one() -> Int = @py { return 1 } = @ts { return 1n }
extern pure fn say(s: Str) -> Int = @py { print("said", s); return 0 } = @ts { console.log("said", s); return 0n }
test "early" {
  defer say("a")
  defer say("b")
  if (one() == 1) { return }
  assert 1 == 2
}
"""

# the same early `return`, with deferred calls that raise, so a tier whose
# passing output carries no console text still shows that they ran
EARLY_RETURN_RAISING = BOOM + """\
extern pure fn one() -> Int = @py { return 1 } = @ts { return 1n }
test "early" {
  defer boom("a")
  defer boom("b")
  if (one() == 1) { return }
  assert 1 == 2
}
"""

UNREACHED = """\
extern pure fn say(s: Str) -> Int = @py { print(s); return 0 } = @ts { console.log(s); return 0n }
test "unreached" {
  assert 1 == 2
  defer say("never printed")
}
"""

BOX = """\
service Box { fn label() -> Str }

component BoxC provides box: Box {
  provide box {
    fn label() = "b"
  }
}
"""

LIFECYCLE = BOX + """\
extern pure fn say(s: Str) -> Int = @py { print("deferred", s); return 0 } = @ts { console.log("deferred", s); return 0n }
lifecycle test "deferred on failure" {
  load BoxC
  let x = call box.label()
  defer say(x)
  assert x == "c"
}
"""

ACQUIRE = (
    "type H = { fd: Int }\n"
    "extern acquire fn open_h(p: Str) -> H undo close_h(result) "
    "= @py { return { \"fd\": 1 } }\n"
    "fn close_h(r: H) { return }\n"
)
DEFERRED_EXTERN = ("extern emission[http] deferred fn ping(k: Str) -> Unit "
                   "= @py { return }\n")
STOP = "fn stop(x: Int) -> Int { return x }\n"

IN_FN = STOP + "fn f(x: Int) -> Int {\n  defer stop(x)\n  return x\n}\n"
NESTED = STOP + 'test "t" {\n  if (true) {\n    defer stop(1)\n  }\n}\n'
SHAPE = 'test "t" {\n  defer 1 + 2\n}\n'
IN_PROP = STOP + 'prop test "p" (a: Int) {\n  defer stop(a)\n  assert a == a\n}\n'
WITNESSED_CALL = BOX + 'lifecycle test "l" {\n  load BoxC\n  defer call box.label()\n}\n'

OUTSIDE = "`defer` is only allowed in a `test` or `lifecycle test` body"
INSIDE_A_BLOCK = "`defer` stands at the top of a test body, not inside a block"

# the self-host oracle document: fns only (the self-host `lower_to_ir` lowers
# a test section beside fns and components), a plain and a lifecycle test
SELFHOST_DOC = STOP + BOX + """\
test "plain" {
  let id = stop(1)
  defer stop(id)
  defer stop(2)
  assert id == 1
}
lifecycle test "life" {
  load BoxC
  let x = call box.label()
  defer stop(1)
  assert x == "b"
}
"""


def _py(src: str, capsys):
    ir = compile_source(src, "f.rvl")
    verdict, detail = run_py(ir)
    return verdict, capsys.readouterr().out


def _ts(src: str, capsys):
    verdict, detail = run_ts(compile_source(src, "f.rvl"))
    out = capsys.readouterr().out
    if verdict == "skip":
        pytest.skip(str(detail))
    return verdict, _ANSI.sub("", out + str(detail))


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "f.rvl")
    return excinfo.value


# ------------------------------------------------------------------ py tier

def test_the_issue_repro_runs_the_deferred_stop_after_the_failed_assert(capsys):
    verdict, out = _py(REPRO, capsys)
    assert verdict == "fail"
    assert "stopped 1" in out, out
    assert out.index("stopped 1") < out.index("FAIL cleanup: f.rvl:6: assert id == 2"), out


def test_defers_run_last_first_and_each_runs_when_an_earlier_one_raised(capsys):
    verdict, out = _py(LIFO, capsys)
    assert verdict == "fail"
    assert ("FAIL lifo: deferred `boom(\"second\")` raised RuntimeError: second\n"
            "deferred `boom(\"first\")` raised RuntimeError: first") in out, out


def test_a_deferred_call_that_raises_after_a_failure_follows_the_failure(capsys):
    verdict, out = _py(AFTER_FAILURE, capsys)
    assert verdict == "fail"
    head = out.index("FAIL after failure: f.rvl:4: assert 1 == 2")
    assert out.index("deferred `boom(\"cleanup\")` raised RuntimeError: cleanup") > head, out


def test_a_defer_the_body_did_not_reach_does_not_run(capsys):
    verdict, out = _py(UNREACHED, capsys)
    assert verdict == "fail"
    assert "FAIL unreached: f.rvl:3: assert 1 == 2" in out, out
    assert "never printed" not in out, out


def test_a_return_in_the_body_still_runs_the_deferred_calls(capsys):
    verdict, out = _py(EARLY_RETURN, capsys)
    assert verdict == "pass", out
    assert "said b" in out and "said a" in out, out
    assert out.index("said b") < out.index("said a"), out


def test_defer_stays_a_contextual_word(capsys):
    """`defer` heads a statement only before an operand on the same line; as a
    name it keeps working, here as the argument of the deferred call."""
    src = STOP + 'test "t" {\n  let defer = 1\n  defer stop(defer)\n  assert defer == 1\n}\n'
    steps = [s["step"] for s in compile_source(src, "f.rvl")["tests"][0]["body"]]
    assert steps == ["let", "defer", "assert"]
    verdict, out = _py(src, capsys)
    assert verdict == "pass", out


def test_a_deferred_call_reads_its_arguments_when_it_runs(capsys):
    """Decided for #3461: the arguments are read when the deferred call runs,
    not when the body reaches the `defer`."""
    src = ('extern pure fn show(x: Int) -> Int = @py { print("show", x); return 0 }\n'
           'test "late" {\n  var x = 1\n  defer show(x)\n  x = 2\n  assert x == 2\n}\n')
    verdict, out = _py(src, capsys)
    assert verdict == "pass", out
    assert "show 2" in out and "show 1" not in out, out


@needs_cordis
def test_defer_in_a_lifecycle_test_runs_after_the_failed_assert(capsys):
    verdict, out = _py(LIFECYCLE, capsys)
    assert verdict == "fail"
    assert "deferred b" in out, out
    assert out.index("deferred b") < out.index("FAIL deferred on failure"), out


SIGNALLED = """\
extern pure fn mark(s: Str) -> Int = @py {
    import os
    with open(os.environ["REVL_3461A_MARK"], "a") as f: f.write(s + "\\n")
    return 0
}
extern pure fn block() -> Int = @py {
    import os, time
    with open(os.environ["REVL_3461A_MARK"], "a") as f: f.write("blocking\\n")
    time.sleep(120)
    return 0
}
test "signalled" {
  defer mark("deferred")
  let r = block()
  assert r == 0
}
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signum, code", [(signal.SIGTERM, 143), (signal.SIGINT, 130)],
                         ids=["SIGTERM", "SIGINT"])
def test_a_stop_signal_still_runs_the_deferred_calls_on_py(tmp_path, signum, code):
    """A signal while the body blocks (#3869's `RunnerStopped`): the deferred
    call runs, then the signal ends the run as before. py only: vitest exits on
    a signal without running teardown."""
    source = tmp_path / "sig.rvl"
    source.write_text(SIGNALLED)
    marker = tmp_path / "mark.txt"
    env = {**os.environ, "REVL_3461A_MARK": str(marker),
           "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")}
    process = subprocess.Popen(
        [sys.executable, "-m", "revl", "test", str(source), "--backend", "py"],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 120
    while "blocking" not in (marker.read_text().split() if marker.exists() else []):
        if process.poll() is not None or time.monotonic() > deadline:
            process.kill()
            out, err = process.communicate()
            pytest.fail(f"the test never blocked:\n{out}\n{err}")
        time.sleep(0.05)
    process.send_signal(signum)
    try:
        out, err = process.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        process.kill()
        out, err = process.communicate()
        pytest.fail(f"the runner did not exit after {signum!r}:\n{out}\n{err}")
    assert process.returncode == code, out + err
    assert marker.read_text().split() == ["blocking", "deferred"], out + err


# ------------------------------------------------------------------ ts tier

def test_the_issue_repro_runs_the_deferred_stop_on_ts(capsys):
    verdict, out = _ts(REPRO, capsys)
    assert verdict == "fail"
    assert "stopped 1n" in out, out


def test_defers_run_last_first_on_ts(capsys):
    verdict, out = _ts(LIFO, capsys)
    assert verdict == "fail"
    second = out.index("deferred `boom(\"second\")` raised Error: second")
    assert out.index("deferred `boom(\"first\")` raised Error: first") > second, out


def test_a_return_in_the_body_still_runs_the_deferred_calls_on_ts(capsys):
    verdict, out = _ts(EARLY_RETURN_RAISING, capsys)
    assert verdict == "fail", out
    second = out.index("deferred `boom(\"b\")` raised Error: b")
    assert out.index("deferred `boom(\"a\")` raised Error: a") > second, out


def test_a_deferred_call_that_raises_after_a_failure_follows_it_on_ts(capsys):
    verdict, out = _ts(AFTER_FAILURE, capsys)
    assert verdict == "fail"
    assert "deferred `boom(\"cleanup\")` raised Error: cleanup" in out, out


def test_a_raised_failure_keeps_its_error_name_on_ts(capsys):
    src = ('extern pure fn bad(s: Str) -> Int = @py { raise TypeError(s) } '
           '= @ts { throw new TypeError(s) }\n' + BOOM +
           'test "named" {\n  defer boom("cleanup")\n  let y = bad("broken")\n  assert y == 0\n}\n')
    verdict, out = _ts(src, capsys)
    assert verdict == "fail"
    head = out.index("TypeError: broken")
    assert out.index("deferred `boom(\"cleanup\")` raised Error: cleanup") > head, out


def test_defer_in_a_lifecycle_test_runs_on_ts(capsys):
    verdict, out = _ts(LIFECYCLE, capsys)
    assert verdict == "fail"
    assert "deferred b" in out, out


# ---------------------------------------------------------------- refusals

def test_defer_in_a_fn_is_refused_outside_a_test():
    error = _refusal(IN_FN)
    assert (error.code, error.category, error.line) == ("TEST_FORM", "defer-outside", 3)
    assert error.message == OUTSIDE
    assert error.plain == ("`defer` runs a call when a test ends: move `defer stop(x)` "
                           "into a `test` body.")


def test_defer_in_a_prop_test_is_refused_outside_a_test():
    error = _refusal(IN_PROP)
    assert (error.code, error.category) == ("TEST_FORM", "defer-outside")


def test_defer_inside_a_block_of_a_test_is_refused_as_nested():
    error = _refusal(NESTED)
    assert (error.code, error.category, error.line) == ("TEST_FORM", "defer-nested", 4)
    assert error.message == INSIDE_A_BLOCK
    assert "move `defer stop(1)` out of the block it is in" in error.plain


def test_defer_over_something_that_is_not_a_call_is_refused_by_shape():
    error = _refusal(SHAPE)
    assert (error.code, error.category) == ("TEST_FORM", "defer-shape")
    assert error.message == "`defer` takes a call, found `1 + 2`"
    assert error.plain == ("`defer` takes a call to run when the test ends: "
                           "write `defer f(...)`.")
    bare = _refusal(STOP + 'test "t" {\n  defer stop\n}\n')
    assert bare.plain.endswith("write `defer stop(...)`."), bare.plain


def test_every_test_form_kind_this_parser_emits_has_its_plain_sentence():
    """Each `defer` refusal kind has a row in the sentence table, and the
    refusal carries it; a merge that drops a row fails here, not as a KeyError
    on an author's program."""
    from revl.parser import TEST_FORM, TEST_FORM_PLAIN
    seen = {}
    for src in (IN_FN, IN_PROP, NESTED, SHAPE, WITNESSED_CALL):
        error = _refusal(src)
        assert error.code == TEST_FORM == "TEST_FORM"
        seen[error.category] = error.plain
    assert set(seen) == {"defer-outside", "defer-nested", "defer-shape"}
    for kind, plain in seen.items():
        assert kind in TEST_FORM_PLAIN
        head = TEST_FORM_PLAIN[kind].split("{name}")[0]
        assert plain and plain.startswith(head), (kind, plain)


def test_a_witnessed_call_cannot_be_deferred():
    error = _refusal(WITNESSED_CALL)
    assert (error.code, error.category) == ("TEST_FORM", "defer-shape")
    assert error.message.startswith("a witnessed `call` cannot be deferred")


@pytest.mark.parametrize("decls,call,category", [
    (ACQUIRE, 'open_h("x")', "acquire"),
    (DEFERRED_EXTERN, 'ping("x")', "deferred"),
], ids=["acquire", "deferred"])
def test_an_extern_behind_defer_is_refused_by_g4(decls, call, category):
    """In a plain test and in a lifecycle test alike: `defer` is not a new
    route to an effectful extern, it only moves when an admitted call runs."""
    plain = _refusal(decls + f'test "t" {{\n  defer {call}\n  assert 1 == 1\n}}\n')
    life = _refusal(decls + BOX + f'lifecycle test "l" {{\n  load BoxC\n  defer {call}\n}}\n')
    for error, name in ((plain, "t"), (life, "l")):
        assert (error.code, error.category) == ("G4", category), error.message
        assert f"the body of test `{name}`" in error.message


# ------------------------------------------------------- the other tiers

@pytest.mark.parametrize("tier", ["go", "rust", "java", "wasm"])
def test_a_tier_that_does_not_lower_defer_says_so_by_name(tier):
    emitter = backend_emitter(tier)
    with pytest.raises(emitter.EmitError) as excinfo:
        emitter.emit(compile_source(REPRO, "f.rvl"))
    text = str(excinfo.value)
    assert "TIER_REFUSED" in text and f"not available on the `{tier}` tier" in text, text
    assert getattr(excinfo.value, "code", None) == "TIER_REFUSED"


def test_the_wasm_lifecycle_driver_says_so_by_name():
    spec = importlib.util.spec_from_file_location(
        "revl_wasm_lifecycle_3461", ROOT / "backends" / "wasm" / "lifecycle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ir = compile_source(STOP + BOX + 'lifecycle test "l" {\n  load BoxC\n'
                        '  defer stop(1)\n  unload BoxC\n}\n', "f.rvl")
    ok, reason = module.classify(ir, ir["tests"][0])
    assert not ok and "TIER_REFUSED" in reason, reason


# ---------------------------------------------------------------- self-host

def _selfhost(rel: str) -> dict:
    ir = compiled_ir(ROOT / "selfhost" / rel)
    spec = importlib.util.spec_from_file_location(
        f"pyemit_selfhost_3461_{rel.split('.')[0]}", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), f"selfhost_{rel}.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def lower_ns():
    return _selfhost("lower.rvl")


@pytest.mark.parametrize("src", [IN_FN, NESTED, SHAPE, IN_PROP, WITNESSED_CALL],
                         ids=["fn", "nested", "shape", "prop", "witnessed-call"])
def test_the_gate_refuses_a_misplaced_defer_as_the_reference_does(lower_ns, src):
    error = _refusal(src)
    assert error.code == "TEST_FORM"
    assert lower_ns["admit_src"](src) == f"TEST_FORM|{error.message}"


def test_a_defer_in_a_block_of_a_lifecycle_test_is_not_a_test_form_refusal(lower_ns):
    """The reference refuses the block itself ("expected a lifecycle
    statement") before it reads the `defer`, so the gate gives no TEST_FORM:
    its verdict is the one it gives the same document with `let`s."""
    body = ('lifecycle test "l" {{\n  load BoxC\n  {a} stop(1)\n'
            '  if (true) {{\n    {b} stop(2)\n  }}\n}}\n')
    with_defer = STOP + BOX + body.format(a="defer", b="defer")
    with_let = STOP + BOX + body.format(a="let y =", b="let z =")
    error = _refusal(with_defer)
    assert error.code != "TEST_FORM"
    assert error.message == "expected a lifecycle statement, found 'if'"
    assert lower_ns["admit_src"](with_defer) == lower_ns["admit_src"](with_let)


@pytest.mark.parametrize("src", [REPRO, LIFO, SELFHOST_DOC],
                         ids=["repro", "lifo", "plain-and-lifecycle"])
def test_the_gate_admits_a_well_placed_defer(lower_ns, src):
    compile_source(src, "f.rvl")
    assert lower_ns["admit_src"](src) == ""


def test_the_selfhost_lowers_the_same_defer_steps(lower_ns):
    native = json.loads(lower_ns["lower_to_ir_at"](SELFHOST_DOC, "f.rvl"))
    reference = compile_source(SELFHOST_DOC, "f.rvl")
    assert native["tests"] == reference["tests"]
    assert [s["step"] for t in native["tests"] for s in t["body"]].count("defer") == 3


@pytest.mark.parametrize("rel,entry,backend", [
    ("emit_py.rvl", "emit_py_src", "python"),
    ("emit_ts.rvl", "emit_ts_src", "typescript"),
], ids=["py", "ts"])
def test_the_selfhost_emitters_render_defer_byte_for_byte(rel, entry, backend):
    emitted = _selfhost(rel)[entry]
    reference = backend_emitter(backend)
    for src in (REPRO, LIFO, LIFECYCLE, SELFHOST_DOC, EARLY_RETURN):
        ir = compile_source(src, "f.rvl")
        want = reference.emit(ir)
        assert "deferred" in want
        assert emitted(ir) == want, src

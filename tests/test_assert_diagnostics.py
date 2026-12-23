"""A failing `assert` in a `test` block must say what the values were.

Before this, both backends threw away the operands the emitter already had:
python emitted a bare `assert`, so the runner (src/revl/test.py) had nothing
to print but "assertion failed", and TypeScript emitted
`expect(x).toBeTruthy()`, which reports `false` and no diff. Recovering the
actual values then cost whoever wrote the test a debugging session over
information the compiler held all along.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402

SOURCE = """
pub fn add(a: Int, b: Int) -> Int { return a + b }

test "comparison" { assert add(2, 2) == 5 }
test "ordering" { assert add(2, 2) < 3 }
test "plain" { assert add(1, 0) > 0 }
test "bare" {
  let ok = add(1, 1) == 3
  assert ok
}
"""


def _emit(backend: str, source: str = SOURCE) -> str:
    spec = importlib.util.spec_from_file_location(
        f"emit_{backend}_assertdiag", ROOT / "backends" / backend / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.emit(compile_source(source, "assertdiag.rvl"))


def _run_python_tests(source: str = SOURCE):
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(_emit("python", source), "assertdiag.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return dict(namespace["REVL_TESTS"])


def test_python_failing_comparison_reports_both_operands():
    tests = _run_python_tests()
    with pytest.raises(AssertionError) as failure:
        tests["comparison"]()
    message = str(failure.value)
    assert message.startswith("assertdiag.rvl:4: assert add(2, 2) == 5"), message
    assert "add(2, 2) == 5" in message, message
    assert "left  = 4" in message, message
    assert "right = 5" in message, message


def test_python_failing_ordering_reports_both_operands():
    tests = _run_python_tests()
    with pytest.raises(AssertionError) as failure:
        tests["ordering"]()
    assert "left  = 4" in str(failure.value)
    assert "right = 3" in str(failure.value)


def test_python_operands_are_evaluated_once():
    """Each side is bound to a temporary and the comparison is made on those.

    The naive version re-renders the operand inside the message, which would
    call it twice — fine for a pure expression's result, wasteful for anything
    expensive, and wrong the moment the stratum grows anything observable. The
    property is structural: the `assert` compares temporaries, never the
    rendered call.
    """
    lines = [line.strip() for line in _emit("python").splitlines()]
    assert "_revl_lhs = add(2, 2)" in lines
    assert any(line.startswith("assert _revl_lhs == _revl_rhs") for line in lines)
    assert not any(line.startswith("assert add(2, 2)") for line in lines)


def test_python_passing_test_still_passes():
    _run_python_tests()["plain"]()


HELPER_SOURCE = """

type R = { status: Int }
fn check(r: R) {
  assert r.status == 303
}
test "via helper" {
  let r: R = { status: 200 }
  check(r)
}
"""

def test_python_helper_assert_names_the_helpers_line():
    """Issue #3499: the same assert inside a helper fn names the helper."""
    tests = _run_python_tests(HELPER_SOURCE)
    with pytest.raises(AssertionError) as failure:
        tests["via helper"]()
    message = str(failure.value)
    assert message.startswith("assertdiag.rvl:5: assert r.status == 303"), message

def test_python_bare_assert_names_its_source_line():
    """Issue #3499: even an assert with no comparison says where it failed."""
    tests = _run_python_tests()
    with pytest.raises(AssertionError) as failure:
        tests["bare"]()
    message = str(failure.value)
    assert message.startswith("assertdiag.rvl:9: assert ok"), message


LIFECYCLE_SOURCE = """
service Box { fn n() -> Int }
component BoxC provides box: Box {
  provide box { fn n() = 1 }
}
lifecycle test "life" {
  load BoxC
  let k = call box.n()
  assert k == 2
  assert k > 0 && k < 1
}
"""


def test_python_lifecycle_assert_reports_both_operands():
    """Issue #3513: an assert in a `lifecycle test` body is rendered as in a
    plain test (source position, the failed `&&` operand, both values), behind
    the driver's own `lifecycle test '<name>': `. It used to say only
    `assertion failed`."""
    lines = [line.strip() for line in _emit("python", LIFECYCLE_SOURCE).splitlines()]
    values = " + '\\n  left  = ' + repr(_revl_lhs) + '\\n  right = ' + repr(_revl_rhs)"
    head = "lifecycle test 'life': assertdiag.rvl:"
    assert ("assert _revl_lhs == _revl_rhs, "
            f'"{head}9: assert k == 2"' + values) in lines, lines
    assert ("assert _revl_lhs < _revl_rhs, "
            f'"{head}10: assert k > 0 && k < 1\\n  failed: k < 1"' + values) in lines
    assert not any("assertion failed" in line for line in lines)


def test_typescript_equality_asserts_through_revl_equality():
    """Assertions must use the *language's* equality, not vitest's.

    This first shipped as `expect(l).toStrictEqual(r)`, for the diff. That was
    wrong once Float became IEEE: `toStrictEqual` uses Object.is and calls
    `NaN` equal to `NaN`, while revl's `==` says they differ — so a passing
    assertion could be testing the opposite of what the program means. It now
    routes through `revlEq` and carries both values in the message, which is
    what the matcher's diff was buying.
    """
    emitted = _emit("typescript")
    # item 143: the assert temporaries carry a `$` sigil so they cannot collide
    # with a user binding named `l`/`r` (a `let r = …` then `assert r == …`).
    assert "expect(revlEq($revl_l, $revl_r)" in emitted, emitted
    assert "function revlEq" in emitted
    # issue #3499: the message names the source position, not only the host code
    assert "assertdiag.rvl:4: assert add(2, 2) == 5" in emitted, emitted
    # a non-equality comparison keeps the truthy form rather than guessing a
    # matcher for every operator
    assert "toBeTruthy()" in emitted


# `assert cond, msg`: a second `Str` operand, evaluated only when the
# condition is false and printed with the failure.
MESSAGE_SOURCE = """
fn code() -> Int { return 1 }
fn stderr() -> Str { return "boom: no such file" }
test "assert with a message" {
  assert code() == 0, "the command failed"
}
test "computed message" {
  assert code() == 0, `failed: ${stderr()}`
}
test "bare with message" {
  let ok = code() == 0
  assert ok, stderr()
}
test "chain with message" {
  assert code() == 1 && code() == 2, "second half"
}
test "message not evaluated on success" {
  assert code() == 1, ["only"][code()]
}
"""


def _run_py_capture(source: str, capsys):
    from revl.test import run_py
    verdict, _ = run_py(compile_source(source, "msg.rvl"))
    return verdict, capsys.readouterr().out


def test_issue_repro_assert_message_is_printed_on_failure(capsys):
    """The issue's exact repro now parses, fails, and prints its message."""
    verdict, out = _run_py_capture(
        'fn code() -> Int { return 1 }\n'
        'test "assert with a message" {\n'
        '  assert code() == 0, "the command failed"\n'
        '}\n', capsys)
    assert verdict == "fail"
    assert "msg.rvl:3: assert code() == 0" in out, out
    assert "left  = 1" in out and "right = 0" in out, out
    assert "message: the command failed" in out, out
    # the message is not part of the shown source text
    assert '== 0, "the command failed"' not in out, out


def test_python_assert_message_variants():
    tests = _run_python_tests(MESSAGE_SOURCE)
    for name, needle in (("assert with a message", "message: the command failed"),
                         ("computed message", "message: failed: boom: no such file"),
                         ("bare with message", "message: boom: no such file"),
                         ("chain with message", "message: second half")):
        with pytest.raises(AssertionError) as failure:
            tests[name]()
        assert needle in str(failure.value), (name, str(failure.value))
    with pytest.raises(AssertionError) as failure:
        tests["chain with message"]()
    assert "failed: code() == 2" in str(failure.value)


def test_python_assert_message_is_not_evaluated_when_the_assert_holds():
    """The message would fault (index out of range) if it were evaluated."""
    _run_python_tests(MESSAGE_SOURCE)["message not evaluated on success"]()


def test_assert_message_must_be_a_str():
    with pytest.raises(Exception, match="Str"):
        compile_source('test "t" { assert 1 == 2, 3 }\n', "msg.rvl")


def test_assert_step_carries_the_message_only_when_written():
    ir = compile_source(MESSAGE_SOURCE, "msg.rvl")
    steps = {t["name"]: [s for s in t["body"] if s["step"] == "assert"]
             for t in ir["tests"]}
    assert steps["assert with a message"][0]["source"] == "code() == 0"
    assert "message" in steps["assert with a message"][0]
    assert all("message" in s for s in steps["chain with message"])
    plain = compile_source('test "p" { assert 1 == 1 }\n', "p.rvl")
    assert all("message" not in s for t in plain["tests"] for s in t["body"])


LIFECYCLE_MESSAGE_SOURCE = """
service Box { fn n() -> Int }
component BoxC provides box: Box {
  provide box { fn n() = 1 }
}
lifecycle test "life" {
  load BoxC
  let k = call box.n()
  assert k == 2, "box returned the wrong count"
}
"""


def test_python_lifecycle_assert_carries_its_message():
    emitted = _emit("python", LIFECYCLE_MESSAGE_SOURCE)
    assert "box returned the wrong count" in emitted, emitted
    assert "message: " in emitted, emitted


def test_typescript_assert_carries_its_message():
    emitted = _emit("typescript", MESSAGE_SOURCE)
    assert '"the command failed"' in emitted, emitted
    assert "message: " in emitted, emitted

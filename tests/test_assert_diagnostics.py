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


RAISES_SOURCE = """
extern pure fn boom(x: Int) -> Int = @py { raise ValueError("refused") }
extern pure fn fine(x: Int) -> Int = @py { return x + 1 }

test "raises" { assert_fails boom(1) }
test "raises with message" { assert_fails boom(1) with "refused" }
test "returns normally" { assert_fails fine(1) with "refused" }
test "wrong message" { assert_fails boom(1) with "accepted" }
"""


def test_python_assert_fails_passes_when_the_extern_raises():
    tests = _run_python_tests(RAISES_SOURCE)
    tests["raises"]()
    tests["raises with message"]()


def test_python_assert_fails_reports_a_normal_return():
    tests = _run_python_tests(RAISES_SOURCE)
    with pytest.raises(AssertionError) as failure:
        tests["returns normally"]()
    message = str(failure.value)
    assert message.startswith("assertdiag.rvl:7: assert_fails fine(1)"), message
    assert "returned normally" in message, message
    assert "returned = 2" in message, message


def test_python_assert_fails_reports_a_message_mismatch():
    tests = _run_python_tests(RAISES_SOURCE)
    with pytest.raises(AssertionError) as failure:
        tests["wrong message"]()
    message = str(failure.value)
    assert message.startswith("assertdiag.rvl:8: assert_fails boom(1)"), message
    assert "expected = 'accepted'" in message, message
    assert "raised   = ValueError: 'refused'" in message, message


def test_assert_fails_is_refused_outside_a_test_body():
    from revl.errors import RevlError  # noqa: PLC0415
    with pytest.raises(RevlError, match="only allowed in a plain `test` body"):
        compile_source(
            'extern pure fn boom(x: Int) -> Int = @py { raise ValueError("no") }\n'
            "fn f() -> Int {\n  assert_fails boom(1)\n  return 0\n}\n",
            "assertdiag.rvl")


def test_assert_fails_needs_a_call():
    from revl.errors import RevlError  # noqa: PLC0415
    with pytest.raises(RevlError, match="takes a call"):
        compile_source('test "t" { assert_fails 1 + 2 }\n', "assertdiag.rvl")


def test_assert_fails_message_must_be_a_str():
    from revl.errors import RevlError  # noqa: PLC0415
    with pytest.raises(RevlError):
        compile_source(
            'extern pure fn boom(x: Int) -> Int = @py { raise ValueError("no") }\n'
            'test "t" { assert_fails boom(1) with 3 }\n', "assertdiag.rvl")

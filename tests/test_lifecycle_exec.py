"""`lifecycle test` executed on the real cordis-py runtime (§7.1).

The proof of this feature is execution, so these tests drive `revl test`
through the backend's own venv — the one with cordis-py installed — and check
both directions: a composition that reverts cleanly passes, and a component
whose `undo` is not the inverse of its acquisition is *caught*. An assertion
that can only pass is not an assertion.

Set up the runtime with `sh backends/python/setup.sh`; without it these skip
(with a reason — never reported as passing).
"""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
CORDIS_PY = ROOT / "backends" / "python" / ".venv" / "bin" / "python"

pytestmark = pytest.mark.skipif(
    not CORDIS_PY.exists(),
    reason="cordis-py runtime not installed (run `sh backends/python/setup.sh`)")


def _revl_test(*args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([str(CORDIS_PY), "-m", "revl", "test", *args],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)


def test_a_composition_that_reverts_cleanly_passes():
    result = _revl_test(str(EXAMPLES / "lifecycle_cache.rvl"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS cache reverts cleanly" in result.stdout
    assert "PASS a reloaded cache starts empty" in result.stdout
    assert "[py] pass: 2 test(s) passed" in result.stdout


def test_a_leak_is_caught():
    """examples/lifecycle_leak.rvl passes every static check: its bracket is
    sound, and what leaks is a composition the test never unloads. The
    lifecycle assertion catches it at runtime, on both halves (R4 and R1).
    (Until issue #1859 the leak was a non-inverse `undo`, which the checker
    now refuses.)"""
    result = _revl_test(str(EXAMPLES / "lifecycle_leak.rvl"))
    assert result.returncode == 1
    assert "FAIL a composition left loaded leaves residue" in result.stdout
    assert "host resources never released" in result.stdout
    assert "open() with no close()" in result.stdout
    assert "(R1)" in result.stdout


def test_a_composition_left_loaded_is_caught(tmp_path):
    """The other half of `no_residue`: R4's introspection delta, which fires
    when the test itself forgets to unload something."""
    source = (EXAMPLES / "lifecycle_cache.rvl").read_text(encoding="utf-8")
    head, _, _ = source.partition('lifecycle test "a reloaded cache starts empty"')
    forgetful = head.replace("  unload PgDatabase\n", "")
    path = tmp_path / "forgetful.rvl"
    path.write_text(forgetful, encoding="utf-8")

    result = _revl_test(str(path))
    assert result.returncode == 1
    assert "host runtime still holds" in result.stdout
    assert "provisions: [] -> ['db']" in result.stdout
    assert "(R4)" in result.stdout


def test_a_failed_assert_chain_names_the_operand_and_its_values(tmp_path):
    """Issue #3513: a `&&` chain in a lifecycle body fails on its first false
    operand, and the report shows the chain on one line, that operand and what
    each side of it was."""
    path = tmp_path / "chain.rvl"
    path.write_text(
        'service Box { fn label() -> Str  fn n() -> Int }\n'
        'component BoxC provides box: Box {\n'
        '  provide box {\n'
        '    fn label() = "b"\n'
        '    fn n() = 1\n'
        '  }\n'
        '}\n'
        'lifecycle test "life" {\n'
        '  load BoxC\n'
        '  let s = call box.label()\n'
        '  let k = call box.n()\n'
        '  assert s == "b" &&\n'
        '    k == 2\n'
        '  unload BoxC\n'
        '}\n', encoding="utf-8")

    result = _revl_test(str(path))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL life: lifecycle test 'life': " in result.stdout
    assert ('chain.rvl:12: assert s == "b" && k == 2\n'
            "  failed: k == 2\n"
            "  left  = 1\n"
            "  right = 2\n") in result.stdout, result.stdout


def test_the_composition_really_ran(tmp_path):
    """Guard against a driver that emits an inert test: the assertions inside
    the body must actually observe the live composition."""
    source = (EXAMPLES / "lifecycle_cache.rvl").read_text(encoding="utf-8")
    head, _, _ = source.partition('lifecycle test "a reloaded cache starts empty"')
    wrong = head.replace('assert hit == Some("v")', 'assert hit == Some("WRONG")')
    path = tmp_path / "wrong.rvl"
    path.write_text(wrong, encoding="utf-8")

    result = _revl_test(str(path))
    assert result.returncode == 1
    assert "FAIL cache reverts cleanly" in result.stdout
    # the failure names the assert as written and what each side was
    assert 'wrong.rvl:50: assert hit == Some("WRONG")\n  left  = ' in result.stdout
    assert "\n  right = " in result.stdout


def test_pure_and_lifecycle_tests_coexist_in_one_document(tmp_path):
    source = (EXAMPLES / "lifecycle_cache.rvl").read_text(encoding="utf-8")
    path = tmp_path / "mixed.rvl"
    path.write_text(source + '\ntest "pure still works" { assert 1 + 1 == 2 }\n',
                    encoding="utf-8")

    result = _revl_test(str(path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[py] pass: 3 test(s) passed" in result.stdout


# The three names the issue #2975 table measured. The driver's own locals were
# emitted bare (`root`, `events`, `baseline`), so a `let` of the same spelling
# either rebound the driver (python) or failed to parse (typescript). This is
# the issue's own program: one binding renamed per test, nothing else.
_DRIVER_LOCAL_SOURCE = """
service Box { fn label() -> Str }

component BoxC provides box: Box {
  provide box {
    fn label() = "b"
  }
}
"""


def _binding_case(name: str) -> str:
    return f'''
lifecycle test "bind {name}" {{
  load BoxC
  let {name} = call box.label()
  assert {name} == "b"
  let again = call box.label()
  assert again == "b"
  unload BoxC
  assert no_residue
}}
'''


def test_a_binding_named_like_a_driver_local_still_runs(tmp_path):
    """issue #2975: before the fix `bind root` failed with an AttributeError
    from the NEXT step and `bind baseline` with a TypeError from the residue
    check; a rename of the binding decided whether the same program ran.
    `Context` is the driver's import: it was assigned inside `_run` and the
    first line raised UnboundLocalError."""
    path = tmp_path / "driver_locals.rvl"
    path.write_text(_DRIVER_LOCAL_SOURCE + "".join(
        _binding_case(n) for n in ("root", "baseline", "events", "Context")),
        encoding="utf-8")

    result = _revl_test(str(path))
    assert result.returncode == 0, result.stdout + result.stderr
    for name in ("root", "baseline", "events", "Context"):
        assert f"PASS bind {name}" in result.stdout
    assert "[py] pass: 4 test(s) passed" in result.stdout

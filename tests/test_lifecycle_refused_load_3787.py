"""`let why = load C with { ... } refused`: a lifecycle test asserts a load
was refused and binds the refusal text (issue #3787).

On base there is no such form: the syntax is a parse error, and a plain
`load` of a refusing component fails the test outright (the runner reports
the failed activation as the test's failure). With the form, the refusal is
the expected outcome, its text binds to `why` (a Str), and `assert
no_residue` still runs afterwards: the refused fiber is torn down with the
load, so it leaves no residue.

Execution runs through `revl test --backend py` (the reference tier); the
frontend half needs no runtime.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="`revl test --backend py` needs the cordis-py runtime; install it "
           "with `sh backends/python/setup.sh` and run under its venv",
)

PAIR = """
service Settings { fn ping() -> Int }

component SettingsStore provides settings: Settings {
  config { token_file: Str }
  if (config.token_file == "/tmp/wide") {
    fail "activation refused: token_file /tmp/wide is too wide"
  }
  provide settings { fn ping() = 1 }
}
"""

SOURCE = PAIR + """
lifecycle test "a refused load binds the refusal text" {
  let why = load SettingsStore with { token_file: "/tmp/wide" } refused
  assert why.indexOf("/tmp/wide") >= 0
  assert no_residue
}
"""


# ------------------------------------------------------------------ IR shape

def test_refused_load_lowers_to_a_bound_refused_step():
    ir = compile_source(SOURCE)
    (unit,) = ir["tests"]
    assert unit["lifecycle"] is True
    assert [step["step"] for step in unit["body"]] == [
        "load", "assert", "assert_no_residue"]
    load, assert_step, residue = unit["body"]
    assert load["component"] == "SettingsStore"
    assert load["refused"] is True
    assert load["bind"] == "why"
    assert load["config"] == {"token_file": {"kind": "lit", "value": "/tmp/wide"}}
    # the binding is a Str, so the assert type-checks over it
    assert assert_step["expr"]["left"]["target"] == {"kind": "var", "name": "why"}
    assert residue["step"] == "assert_no_residue"


def test_a_plain_load_step_is_unchanged_by_this_feature():
    ir = compile_source(PAIR + """
    lifecycle test "t" { load SettingsStore with { token_file: "/tmp/ok" } }
    """)
    (load,) = ir["tests"][0]["body"]
    assert load == {"step": "load", "component": "SettingsStore",
                    "config": {"token_file": {"kind": "lit", "value": "/tmp/ok"}}}


def test_a_refused_load_leaves_nothing_loaded_at_compile_time():
    with pytest.raises(RevlError) as excinfo:
        compile_source(PAIR + """
        lifecycle test "t" {
          let why = load SettingsStore with { token_file: "/tmp/wide" } refused
          call settings.ping()
        }
        """)
    assert "no provider for key `settings`" in str(excinfo.value)
    with pytest.raises(RevlError) as excinfo:
        compile_source(PAIR + """
        lifecycle test "t" {
          let why = load SettingsStore with { token_file: "/tmp/wide" } refused
          unload SettingsStore
        }
        """)
    assert "`SettingsStore` is not loaded at this point" in str(excinfo.value)


def test_refused_without_a_binding_is_a_parse_error():
    with pytest.raises(RevlError) as excinfo:
        compile_source(PAIR + """
        lifecycle test "t" { load SettingsStore with { token_file: "/tmp/wide" } refused }
        """)
    assert "`refused` needs a binding" in str(excinfo.value)


# ------------------------------------------------------------------ execution

def _revl_test(path: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "src"), env.get("PYTHONPATH", "")])
    return subprocess.run(
        [sys.executable, "-P", "-m", "revl", "test", str(path), "--backend", "py"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)


@needs_cordis
def test_a_refused_load_passes_and_binds_the_text(tmp_path):
    path = tmp_path / "refused.rvl"
    path.write_text(SOURCE, encoding="utf-8")
    result = _revl_test(path)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "PASS a refused load binds the refusal text" in out


@needs_cordis
def test_a_refused_load_that_activates_fails_the_test(tmp_path):
    path = tmp_path / "not_refused.rvl"
    path.write_text(PAIR + """
    lifecycle test "expected refusal but it activated" {
      let why = load SettingsStore with { token_file: "/tmp/ok" } refused
      assert why.indexOf("/tmp/ok") >= 0
      assert no_residue
    }
    """, encoding="utf-8")
    result = _revl_test(path)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert "was expected to be refused, but it activated" in out


@needs_cordis
def test_a_refusal_text_that_misses_the_substring_fails_the_assert(tmp_path):
    path = tmp_path / "wrong_text.rvl"
    path.write_text(PAIR + """
    lifecycle test "wrong substring" {
      let why = load SettingsStore with { token_file: "/tmp/wide" } refused
      assert why.indexOf("/tmp/other") >= 0
      assert no_residue
    }
    """, encoding="utf-8")
    result = _revl_test(path)
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert 'why.indexOf("/tmp/other") >= 0' in out, out
    assert "left  = -1" in out, out

"""LOW-1 (#4479): `load_arm_prompt` evaluated the arm-src assignment with
`eval(compile(ast.Expression(node.value), path, "eval"), {})`.

CPython injects `__builtins__` into the `{}` globals, so the evaluated
expression could reach `__import__` and run arbitrary code from the driver
file. Reproduced on base: a driver assigning
`SYS_WARM = __import__("pathlib").Path(...).write_text("PWNED") or "prompt"`
wrote the file when the prompt was loaded.

The value is now read with `ast.literal_eval`: only literal prompts are
accepted, and an expression prompt (f-string, concatenation, call) refuses
with a clear KeyError instead of executing. eval-with-emptied-builtins is
not a substitute — object-graph traversal escapes it (issue #4459).

Behavior change, documented: expression prompts are no longer accepted.
No in-repo arm-src consumers exist to verify against; the bench tool is a
local developer harness and the finding rates this defense-in-depth.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _bench_module():
    spec = importlib.util.spec_from_file_location(
        "bench_agentic3_under_test",
        ROOT / "bench" / "agentic" / "gen3" / "bench_agentic3.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bench():
    return _bench_module()


def test_a_driver_assignment_cannot_execute_code(bench, tmp_path):
    """The finding's reproducer: on base the write_text fired and the file
    existed; now the load refuses and nothing runs."""
    pwned = tmp_path / "pwned"
    driver = tmp_path / "driver.py"
    driver.write_text(
        f'SYS_WARM = __import__("pathlib").Path({str(pwned)!r}).write_text("PWNED") or "prompt"\n',
        encoding="utf-8")
    with pytest.raises(KeyError) as raised:
        bench.load_arm_prompt(str(driver), "SYS_WARM")
    assert "literal prompt" in str(raised.value)
    assert not pwned.exists()


def test_a_literal_prompt_still_loads_byte_identical(bench, tmp_path):
    """Control: the healthy path is unchanged."""
    driver = tmp_path / "driver.py"
    driver.write_text('SYS_WARM = "You are a warm assistant."\n',
                     encoding="utf-8")
    assert bench.load_arm_prompt(str(driver), "SYS_WARM") == "You are a warm assistant."


def test_a_multiline_literal_prompt_still_loads(bench, tmp_path):
    driver = tmp_path / "driver.py"
    driver.write_text('SYS_WARM = """line one\nline two"""\n', encoding="utf-8")
    assert bench.load_arm_prompt(str(driver), "SYS_WARM") == "line one\nline two"


def test_an_expression_prompt_refuses_with_a_clear_error(bench, tmp_path):
    """Documented behavior change: f-strings and concatenations are no
    longer evaluated; they refuse instead of executing."""
    driver = tmp_path / "driver.py"
    driver.write_text('SYS_WARM = f"hello {1 + 1}"\n', encoding="utf-8")
    with pytest.raises(KeyError) as raised:
        bench.load_arm_prompt(str(driver), "SYS_WARM")
    assert "literal prompt" in str(raised.value)

    driver.write_text('SYS_WARM = "a" + "b"\n', encoding="utf-8")
    with pytest.raises(KeyError):
        bench.load_arm_prompt(str(driver), "SYS_WARM")


def test_a_missing_variable_still_raises_key_error(bench, tmp_path):
    """Control: the not-found path is unchanged."""
    driver = tmp_path / "driver.py"
    driver.write_text('OTHER = "x"\n', encoding="utf-8")
    with pytest.raises(KeyError) as raised:
        bench.load_arm_prompt(str(driver), "SYS_WARM")
    assert "not found" in str(raised.value)

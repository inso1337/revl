"""The stdlib Int module (issue #4147, stdlib/int.rvl): `int_min`, `int_max`,
`int_abs` and `int_clamp`, executed on all six tiers."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

TIERS = ["py", "ts", "rust", "go", "java", "wasm"]

# The smallest Int has no literal spelling (docs/arithmetic.md), so it is computed.
PRELUDE = """\
use "stdlib/int.rvl" { int_min, int_max, int_abs, int_clamp }
fn least() -> Int { return 0 - 9223372036854775807 - 1 }
"""

BLOCKS = PRELUDE + """\
test "int_min" {
  assert int_min(1, 2) == 1
  assert int_min(2, 1) == 1
  assert int_min(-3, -3) == -3
  assert int_min(least(), 9223372036854775807) == least()
}
test "int_max" {
  assert int_max(1, 2) == 2
  assert int_max(2, 1) == 2
  assert int_max(-3, -3) == -3
  assert int_max(least(), 9223372036854775807) == 9223372036854775807
}
test "int_abs" {
  assert int_abs(5) == 5
  assert int_abs(-5) == 5
  assert int_abs(0) == 0
  assert int_abs(9223372036854775807) == 9223372036854775807
  assert int_abs(least() + 1) == 9223372036854775807
}
test "int_clamp" {
  assert int_clamp(5, 1, 9) == 5
  assert int_clamp(0, 1, 9) == 1
  assert int_clamp(10, 1, 9) == 9
  assert int_clamp(1, 1, 9) == 1
  assert int_clamp(9, 1, 9) == 9
  assert int_clamp(5, 3, 3) == 3
  assert int_clamp(least(), least(), 0) == least()
}
test "int_clamp with lo above hi answers hi" {
  assert int_clamp(0, 9, 1) == 1
  assert int_clamp(5, 9, 1) == 1
  assert int_clamp(10, 9, 1) == 1
}
"""

ABS_OF_LEAST = PRELUDE + """\
test "int_abs of the smallest Int" { assert int_abs(least()) != 0 }
"""


def _run(tier, source, tmp_path):
    main = tmp_path / "main.rvl"
    main.write_text(source, encoding="utf-8")
    status, message = RUNNERS[tier](compile_files([str(main)]))
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    return status, message


@pytest.mark.parametrize("tier", TIERS)
def test_int_helpers_run_on_every_tier(tier, tmp_path):
    status, message = _run(tier, BLOCKS, tmp_path)
    assert status == "pass", f"{tier} failed: {message}"
    assert "5 test(s) passed" in message


@pytest.mark.parametrize("tier", TIERS)
def test_int_abs_of_the_smallest_int_faults(tier, tmp_path, capfd):
    status, message = _run(tier, ABS_OF_LEAST, tmp_path)
    assert status == "fail", f"{tier}: {message}"
    out, err = capfd.readouterr()
    # a wasm trap carries no message (docs/arithmetic.md)
    assert ("unreachable" if tier == "wasm" else "revl: Int overflow") in message + out + err

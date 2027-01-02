"""The specified Float math surface (docs/arithmetic.md, "Float math").

Each operation is executed on a tier against pinned values; Float -> Int of
NaN, infinity and an out-of-range value must fault on every tier.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from revl import compile_source  # noqa: E402
from revl.test import RUNNERS  # noqa: E402

TIERS = ("py", "ts", "wasm")

PINNED = """
pub fn sq(x: Float) -> Float { return x.sqrt() }
pub fn fl(x: Float) -> Float { return x.floor() }
pub fn ce(x: Float) -> Float { return x.ceil() }
pub fn ro(x: Float) -> Float { return x.round() }
pub fn tr(x: Float) -> Float { return x.trunc() }
pub fn ab(x: Float) -> Float { return x.abs() }
pub fn lo(a: Float, b: Float) -> Float { return a.min(b) }
pub fn hi(a: Float, b: Float) -> Float { return a.max(b) }
pub fn fi(x: Float) -> Int { return x.floor_to_int() }
pub fn ti(x: Float) -> Int { return x.trunc_to_int() }
pub fn ri(x: Float) -> Int { return x.round_to_int() }
pub fn tf(n: Int) -> Float { return n.to_float() }
test "sqrt 2" { assert sq(2.0) == 1.4142135623730951 }
test "sqrt 4" { assert sq(4.0) == 2.0 }
test "sqrt negative is NaN" { assert sq(0.0 - 1.0) != sq(0.0 - 1.0) }
test "floor -0.5" { assert fl(0.0 - 0.5) == 0.0 - 1.0 }
test "floor -0.5 renders" { assert fl(0.0 - 0.5).to_str() == "-1" }
test "ceil -0.5 keeps the sign" { assert 1.0 / ce(0.0 - 0.5) < 0.0 }
test "ceil 1.2" { assert ce(1.2) == 2.0 }
test "round 0.5" { assert ro(0.5) == 1.0 }
test "round 2.5" { assert ro(2.5) == 3.0 }
test "round -2.5" { assert ro(0.0 - 2.5) == 0.0 - 3.0 }
test "round 0.49999999999999994" { assert ro(0.49999999999999994) == 0.0 }
test "trunc -1.7" { assert tr(0.0 - 1.7) == 0.0 - 1.0 }
test "floor infinity" { assert fl(1e308 * 10.0) == 1e308 * 10.0 }
test "abs" { assert ab(0.0 - 3.5) == 3.5 }
test "min" { assert lo(1.0, 2.0) == 1.0 }
test "max" { assert hi(1.0, 2.0) == 2.0 }
test "min NaN" { let n = 0.0 / 0.0 assert lo(n, 1.0) != lo(n, 1.0) }
test "max NaN" { let n = 0.0 / 0.0 assert hi(1.0, n) != hi(1.0, n) }
test "floor_to_int" { assert fi(0.0 - 0.5) == 0 - 1 }
test "trunc_to_int" { assert ti(0.0 - 1.7) == 0 - 1 }
test "round_to_int" { assert ri(2.5) == 3 }
test "round_to_int is an Int" { assert ri(2.5).to_str() == "3" }
test "floor_to_int is an Int" { assert fi(0.0 - 0.5).to_str() == "-1" }
test "trunc_to_int is an Int" { assert ti(0.0 - 1.7).to_str() == "-1" }
test "round_to_int negative half" { assert ri(0.0 - 0.5) == 0 - 1 }
test "to_float" { assert tf(3) == 3.0 }
"""

FAULTS = {
    "nan": "pub fn f() -> Int { return (0.0 / 0.0).floor_to_int() }",
    "inf": "pub fn f() -> Int { return (1e308 * 10.0).trunc_to_int() }",
    "range": "pub fn f() -> Int { return 1e19.round_to_int() }",
}


@pytest.mark.parametrize("tier", TIERS)
def test_pinned_values(tier):
    status, message = RUNNERS[tier](compile_source(PINNED, "float_math.rvl"))
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status == "pass", f"{tier}: {message}"


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("case", sorted(FAULTS))
def test_float_to_int_faults(tier, case, capsys):
    src = FAULTS[case] + '\ntest "faults" { assert f() == 0 }\n'
    status, message = RUNNERS[tier](compile_source(src, "float_to_int.rvl"))
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    assert status != "pass", f"{tier}: {message}"
    if tier != "wasm":
        # a wasm trap carries no payload (docs/arithmetic.md), so only the
        # hosted tiers can name the reason
        out = capsys.readouterr().out + str(message)
        assert "Float to Int out of range" in out, f"{tier}: {out}"

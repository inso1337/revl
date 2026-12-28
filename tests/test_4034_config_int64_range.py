"""Issue #4034: an `Int` config value outside the 64-bit range is refused
before boot, on every host door.

`Int` is 64-bit two's complement (docs/arithmetic.md), and a source literal
outside that range never reaches a tier — the lexer refuses it
(`Int literal is outside the 64-bit range`). The host doors deliver DATA, not
source, so that check never saw their values: an `--env` file, a `--config`
host table and the MCP load seam all booted a component with `big=10^26`,
which py reads exactly and the other tiers read as whatever their `Int`
representation does with it — the tiers disagree about the same boot.

The range check now rides the value checks each door already runs:

  * the environment contract (`run._contract_violations`, shared by
    `revl run --env`, `revl serve --env` and the MCP `revl_load` seam);
  * the host `--config` table (`composition._check_config`, via
    `configure_rows_from_host`, and `unfit_config` for the routes that skip
    it — config externs, watch reload, placement swap).

The walk (`composition.int_range_misfit`) mirrors `config_misfit`'s shape —
`Opt`/`Secret` unwrap, `List` elements, `Map` values, record fields, a
variant or `Result` payload — so a nested `Int` is held to the same range as
a top-level one. Like every contract diagnostic it names the field and the
range and NEVER the value: a config field may be a credential.

A composition row cannot express an out-of-range literal at all, so the row
side of `_check_config` never fires; the check there is defense in depth for
the host-table side.

Not done here (refs #3441): the same gap at the extern boundary — an
extern argument delivered from host data is not range-checked either.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_source  # noqa: E402
from revl.composition import configure_rows_from_host, unfit_config  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.run import _env_contract_problem, _merge_env  # noqa: E402

LO = -(2 ** 63)
HI = 2 ** 63 - 1
BIG = 10 ** 26
RANGE = "(-9223372036854775808 to 9223372036854775807)"

BOOT = """\
service Env { fn port() -> Int }
boot component B provides env: Env {
  config { big: Int, items: List[Int], maybe: Opt[Int], ratio: Float, note: Str }
  provide env { fn port() = config.big }
}
"""

TYPED = """\
type Rec = { cap: Int, name: Str }
type Shape = Circle(Int) | Point
service Env { fn port() -> Int }
boot component B provides env: Env {
  config { rec: Rec, shape: Shape, m: Map[Str, Int] }
  provide env { fn port() = 1 }
}
"""

PLAIN = """\
service Env { fn name() -> Str }
component C provides env: Env {
  config { big: Int, items: List[Int] }
  provide env { fn name() = "c" }
}
"""

#: the e2e refusal program: one required field, so the range refusal is the
#: only problem the run can report
E2E_BOOT = """\
service Env { fn port() -> Int }
boot component B provides env: Env {
  config { big: Int }
  provide env { fn port() = config.big }
}
"""

#: the admitted e2e boot proves the value ARRIVED, not just that the boot
#: passed: the probe indexes a one-element list by `port - (2^63-1)`, which
#: is 0 only when the boot component received exactly 2^63-1 — any other
#: in-range value traps the fiber and the run exits nonzero.
ARRIVAL = """\
service Env { fn port() -> Int }
service Check { emission fn ok() -> Int }
boot component B provides env: Env {
  config { big: Int }
  provide env { fn port() = config.big }
}
component C requires env: Env provides check: Check {
  provide check {
    fn ok() -> Int {
      let port = env.port()
      let a = [1]
      return a[port - 9223372036854775807]
    }
  }
}
component D requires check: Check { emit check.ok() }
"""


def _ir(src: str) -> dict:
    return compile_source(src, "boot.rvl")


def _first_problem(problem: str | None) -> str:
    assert problem is not None
    return problem.split("\n")[1]


# ── the --env door: the issue's done-when ──────────────────────────────────


@pytest.mark.parametrize("value,admitted", [
    (HI, True), (LO, True), (0, True),
    (HI + 1, False), (LO - 1, False), (BIG, False),
])
def test_the_env_door_holds_the_64_bit_range(value, admitted):
    problem = _env_contract_problem(_ir(BOOT), {"big": value}, {})
    if admitted:
        assert problem is None
    else:
        line = _first_problem(problem)
        assert '"big" is declared Int' in line
        assert "outside the 64-bit range" in line
        assert RANGE in line


def test_the_refusal_names_the_field_and_the_range_never_the_value():
    problem = _env_contract_problem(_ir(BOOT), {"big": BIG}, {})
    assert problem is not None
    assert str(BIG) not in problem


def test_a_bool_still_does_not_pass_as_an_int():
    problem = _env_contract_problem(_ir(BOOT), {"big": True}, {})
    assert problem is not None
    assert "outside the 64-bit range" not in problem


def test_other_declared_types_are_untouched():
    ir = _ir(BOOT)
    assert _env_contract_problem(ir, {"ratio": BIG}, {}) is None
    assert _env_contract_problem(ir, {"note": str(BIG)}, {}) is None


# ── nested Ints are held to the same range ─────────────────────────────────


@pytest.mark.parametrize("env,needle", [
    ({"items": [1, BIG]}, "at a `List[Int]` element"),
    ({"maybe": BIG}, "outside the 64-bit range"),
    ({"rec": {"cap": BIG, "name": "x"}}, "at record field `cap`"),
    ({"shape": {"$kind": "Circle", "$value": BIG}}, "at case `Circle` payload"),
    ({"m": {"k": BIG}}, "at a `Map[Str, Int]` value"),
])
def test_a_nested_int_outside_the_range_is_refused(env, needle):
    src = TYPED if ("rec" in env or "shape" in env or "m" in env) else BOOT
    line = _first_problem(_env_contract_problem(_ir(src), env, {}))
    assert "outside the 64-bit range" in line
    assert needle in line
    assert str(BIG) not in line


@pytest.mark.parametrize("env", [
    {"items": [1, HI]},
    {"maybe": None},
    {"maybe": LO},
    {"rec": {"cap": HI, "name": "x"}},
    {"shape": {"$kind": "Point"}},
    {"shape": {"$kind": "Circle", "$value": LO}},
    {"m": {"k": HI}},
])
def test_a_nested_int_inside_the_range_is_admitted(env):
    src = TYPED if ("rec" in env or "shape" in env or "m" in env) else BOOT
    assert _env_contract_problem(_ir(src), env, {}) is None


def test_the_admitted_value_seats_exactly():
    ir = _ir(BOOT)
    assert _env_contract_problem(ir, {"big": HI}, {}) is None
    merged = _merge_env(ir, {"big": HI}, {})
    assert merged["B"]["big"] == HI


# ── the --config host table door ───────────────────────────────────────────


def test_the_host_table_door_refuses_and_names_the_field():
    with pytest.raises(RevlError) as caught:
        configure_rows_from_host(_ir(PLAIN), {"C": {"big": BIG}},
                                 "<--config>", required=False)
    text = str(caught.value)
    assert "config field `big` of component `C`" in text
    assert "host config" in text
    assert "outside the 64-bit range" in text
    assert RANGE in text
    assert str(BIG) not in text


def test_the_host_table_door_refuses_a_nested_int():
    with pytest.raises(RevlError) as caught:
        configure_rows_from_host(_ir(PLAIN), {"C": {"items": [1, BIG]}},
                                 "<--config>", required=False)
    assert "at a `List[Int]` element" in str(caught.value)


def test_the_host_table_door_admits_the_boundary():
    ir = configure_rows_from_host(_ir(PLAIN), {"C": {"big": HI}},
                                  "<--config>", required=False)
    assert ir is not None


def test_the_unfit_route_refuses_too():
    refused = unfit_config(_ir(PLAIN), {"C": {"big": BIG}}, "<--config>")
    assert refused is not None
    assert "outside the 64-bit range" in str(refused)
    assert str(BIG) not in str(refused)
    assert unfit_config(_ir(PLAIN), {"C": {"big": HI}}, "<--config>") is None


# ── end to end: the issue's boot test ──────────────────────────────────────


def _write(tmp_path: Path, app: str, env: dict) -> tuple[str, str]:
    app_file = tmp_path / "app.rvl"
    app_file.write_text(app, encoding="utf-8")
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps(env), encoding="utf-8")
    return str(app_file), str(env_file)


def _cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", *args],
        capture_output=True, text=True, timeout=180, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_an_out_of_range_env_value_is_refused_before_any_runtime(
        tmp_path, backend):
    """The refusal precedes the runtime import, so it needs no tier."""
    app, env_file = _write(tmp_path, E2E_BOOT, {"big": HI + 1})
    done = _cli(tmp_path, app, "--backend", backend, "--env", env_file, "--once")
    out = done.stdout + done.stderr
    assert done.returncode != 0
    assert '"big" is declared Int' in out
    assert "outside the 64-bit range" in out
    assert str(HI + 1) not in out.replace(RANGE, "")
    assert "missing required" not in out


def test_the_boundary_value_boots_and_arrives(tmp_path):
    if importlib.util.find_spec("cordis") is None:
        pytest.skip("cordis-py is not installed (sh backends/python/setup.sh)")
    app, env_file = _write(tmp_path, ARRIVAL, {"big": HI})
    done = _cli(tmp_path, app, "--env", env_file, "--once")
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_wrong_in_range_value_traps_the_arrival_probe(tmp_path):
    """The contrast case: the same boot with a different in-range value fails
    the probe, so the green boot above really read 2^63-1 out of the env
    file rather than booting past a value nobody looked at."""
    if importlib.util.find_spec("cordis") is None:
        pytest.skip("cordis-py is not installed (sh backends/python/setup.sh)")
    app, env_file = _write(tmp_path, ARRIVAL, {"big": HI - 1})
    done = _cli(tmp_path, app, "--env", env_file, "--once")
    assert done.returncode != 0

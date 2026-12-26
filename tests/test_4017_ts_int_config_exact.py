"""An `Int` boot config value boots with the same value on py and ts (#4017).

The ts tier's `Int` is a `bigint` (docs/arithmetic.md). The node runner's spec
reaches it through JSON.parse, which made an `Int` config value a JS `number`:
rounded past 2^53 (`10^26` booted as `1e+26`), and not a `bigint` below it
either. py keeps the value exact. The spec now carries each `Int` config
value's decimal text (`intConfig`) and the runner rebuilds the field with
`BigInt`, so the value arrives exact by its declared type.

The same holds at any depth (`List[Int]`, `Opt[Int]`, `Map[Str, Int]`, a
record field): the spec lists each `Int`'s path with its text. A variant that
can hold an `Int` is refused on ts, naming the field. The components'
activations refuse to boot unless each value received is the one given, so a
tier that boots with a different value fails the load.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402

APP = """\
type Pt = { x: Int, label: Str }

service Env { fn ok() -> Int }
service Other { fn ok() -> Int }

boot component B provides env: Env {
  config {
    small: Int, zero: Int, neg: Int, big: Int, dflt: Int = 7,
    xs: List[Int], o: Opt[Int], ratio: Float = 1.0,
  }
  if (config.small != 5) { fail "small is not 5" }
  if (config.zero != 0) { fail "zero is not 0" }
  if (config.neg != 0 - 9007199254740993) { fail "neg is not -(2^53 + 1)" }
  if (config.big / 1000000000000 != 100000000000000) { fail "big is not 10^26" }
  if (config.dflt != 7) { fail "dflt is not 7" }
  if (config.xs[0] != 5) { fail "xs[0] is not 5" }
  if (config.xs[1] != 9007199254740993) { fail "xs[1] is not 2^53 + 1" }
  if (config.o != Some(9007199254740993)) { fail "o is not Some(2^53 + 1)" }
  provide env { fn ok() = 1 }
}

component C provides other: Other {
  config { m: Map[Str, Int], p: Pt }
  if (config.m["a"] != 9007199254740993) { fail "m.a is not 2^53 + 1" }
  if (config.p.x != 9007199254740993) { fail "p.x is not 2^53 + 1" }
  provide other { fn ok() = 1 }
}
"""

#: the boot component's values, through an `--env` file (a flat table)
ENV = {"small": 5, "zero": 0, "neg": -(2 ** 53 + 1), "big": 10 ** 26,
       "xs": [5, 2 ** 53 + 1], "o": 2 ** 53 + 1, "ratio": 3}

#: the plain component's nested values, through the host `--config` table
HOST = {"C": {"m": {"a": 2 ** 53 + 1}, "p": {"x": 2 ** 53 + 1, "label": "l"}}}

SHAPE = """\
type Shape = Point(Int) | Empty
service S { fn ok() -> Int }
component C provides s: S {
  config { s: Shape }
  provide s { fn ok() = 1 }
}
"""


_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",") if t.strip()}


def _need(tier: str, reason: str | None) -> None:
    if reason is None:
        return
    if tier in _REQUIRED:
        pytest.fail(f"REVL_REQUIRE_TIERS names {tier}, but {reason}")
    pytest.skip(reason)


def _need_tier(tier: str) -> None:
    reason = None
    if tier == "ts":
        if shutil.which("node") is None:
            reason = "node is not on PATH"
        elif not (ROOT / "backends" / "typescript" / "node_modules" / "cordis").is_dir():
            reason = "cordis-ts is not installed (cd backends/typescript && npm ci)"
    elif importlib.util.find_spec("cordis") is None:
        reason = "the cordis-py runtime is not installed (sh backends/python/setup.sh)"
    _need(tier, reason)


def test_int_config_text_lists_every_int_path_as_exact_text():
    from revl.placement import int_config_text
    ir = compile_source(APP, "boot_4017.rvl")
    config = {"B": {**ENV, "dflt": 7}, **HOST}
    big = str(2 ** 53 + 1)
    assert int_config_text(ir, config) == {
        "B": [[["small"], "5"], [["zero"], "0"], [["neg"], "-" + big],
              [["big"], str(10 ** 26)], [["dflt"], "7"],
              [["xs", 0], "5"], [["xs", 1], big], [["o"], big]],
        "C": [[["m", "a"], big], [["p", "x"], big]],
    }


def test_int_config_text_refuses_an_int_inside_a_variant_by_field():
    from revl.placement import IntConfigRefusal, int_config_text
    ir = compile_source(SHAPE, "shape_4017.rvl")
    with pytest.raises(IntConfigRefusal) as err:
        int_config_text(ir, {"C": {"s": {"$kind": "Point", "$value": 3}}})
    assert 'config field "s" of C' in str(err.value)
    assert "ts tier" in str(err.value)


@pytest.mark.parametrize("tier", ["py", "ts"])
def test_int_config_values_boot_exact_at_every_depth(tier, tmp_path):
    _need_tier(tier)
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    env = tmp_path / "boot.json"
    env.write_text(json.dumps(ENV), encoding="utf-8")
    host = tmp_path / "host.json"
    host.write_text(json.dumps(HOST), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "run", str(app), "--backend", tier,
         "--once", "--env", str(env), "--config", str(host)],
        capture_output=True, text=True, timeout=600, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "is not" not in out, out
    assert "load error" not in out, out


def test_a_set_of_int_is_not_a_config_type():
    """`Set[Int]` cannot reach the walk: the checker refuses a `Set` config
    field on every tier, so no `Set` value is ever carried."""
    from revl.errors import RevlError
    source = APP.replace("xs: List[Int],", "xs: List[Int], ss: Set[Int],")
    with pytest.raises(RevlError) as err:
        compile_source(source, "set_4017.rvl")
    assert "config field `ss`" in str(err.value)
    assert "Set" in str(err.value)


# --- placement: the node process spec and the swap successor ----------------

_PLACED = """\
service Cache { async fn get(k: Str) -> Int }

component MemCache provides cache: Cache {
  config { n: Int, ns: List[Int] }
  provide cache { async fn get(k) = config.n }
}
"""

_PLACED_TOML = """\
[processes.provider]
components = ["MemCache"]

[config.MemCache]
n = 9007199254740993
ns = [5, 9007199254740993]
"""


def test_swap_successor_on_node_carries_the_int_config(tmp_path, monkeypatch):
    """A `revl swap` onto the ts tier builds its successor spec on its own;
    it carries `intConfig` as the boot path does, so the successor's `Int`
    config arrives exact rather than rounded."""
    from revl import placement as _placement
    from test_swap import _wire_conductor, _write
    app = _write(tmp_path, "app.rvl", _PLACED)
    plc = _write(tmp_path, "app.toml", _PLACED_TOML)
    procs = _wire_conductor(tmp_path, monkeypatch, ["swap MemCache --to ts", ":q"])
    # the successor's process is scripted, so its module is never built
    monkeypatch.setattr(_placement, "_emit_ts_module",
                        lambda ir, tmp: str(tmp / "mod.ts"))
    assert _placement.run_placement([app], plc, once=False) == 0
    succ = [n for n in procs if n.startswith("MemCache__t")]
    assert succ, list(procs)
    big = str(2 ** 53 + 1)
    assert procs[succ[0]].spec.get("intConfig") == {
        "MemCache": [[["n"], big], [["ns", 0], "5"], [["ns", 1], big]]}


def test_placement_refuses_an_int_variant_on_a_node_process(tmp_path, capsys):
    """The boot path refuses, naming the field, with the same exit as
    `revl run --backend ts`, instead of a traceback."""
    from revl import placement as _placement
    from test_swap import _write
    app = _write(tmp_path, "app.rvl", SHAPE)
    plc = _write(tmp_path, "app.toml",
                 '[processes.p]\nbackend = "ts"\ncomponents = ["C"]\n\n'
                 '[config.C]\ns = { "$kind" = "Point", "$value" = 3 }\n')
    assert _placement.run_placement([app], plc, once=True) == 2
    err = capsys.readouterr().err
    assert 'config field "s" of C' in err
    assert "ts tier" in err

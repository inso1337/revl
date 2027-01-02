"""A config `Int` outside the 64-bit range is refused before boot (#4034).

`Int` is 64-bit two's complement on every tier (docs/arithmetic.md), and an
`Int` literal past that range is refused at compile. A config value is the
same value arriving from the host, so it follows the same rule at every door:
the `--env` file, the host `--config` table (at any depth: `List`, `Opt`,
`Map`, a record) and a config default. The refusal names the field and the
range, never the value, and comes before any runtime starts, so it is the same
on every tier. The bounds themselves are admitted.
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

from revl import compile_source  # noqa: E402
from revl.composition import configure_rows_from_host  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.run import _env_contract_problem  # noqa: E402

MAX = 2 ** 63 - 1
MIN = -(2 ** 63)
RANGE = f"[{MIN}, {MAX}]"

APP = """\
type Lim = { cap: Int }

service Env { fn ok() -> Int }
service Other { fn ok() -> Int }

boot component B provides env: Env {
  config { big: Int, xs: List[Int], o: Opt[Int] = 1 }
  provide env { fn ok() = 1 }
}

component C provides other: Other {
  config { lim: Lim, m: Map[Str, Int] }
  provide other { fn ok() = 1 }
}
"""

ENV_OK = {"big": MAX, "xs": [MIN, 1], "o": MAX}
HOST_OK = {"C": {"lim": {"cap": MIN}, "m": {"a": MAX}}}

#: On ts the same bounds boot only in the flat fields: main's runner renders a
#: top-level bigint config value in its trace line but still throws on one
#: nested in a `List`/`Map`/record ("Do not know how to serialize a BigInt",
#: pre-existing on main after #4337, whose tests cover flat fields only; #4033's
#: nested-bigint rendering fixes it). The nested fields therefore boot small on
#: ts; the bounds themselves are admitted at every depth by the preflight above.
ENV_OK_TS = {"big": MAX, "xs": [1, 1], "o": MAX}
HOST_OK_TS = {"C": {"lim": {"cap": 1}, "m": {"a": 1}}}

#: (door, field, env values, host table, the path the refusal names)
REFUSED = [
    ("env", "big", {**ENV_OK, "big": MAX + 1}, HOST_OK, None),
    ("env", "big", {**ENV_OK, "big": MIN - 1}, HOST_OK, None),
    ("env", "xs", {**ENV_OK, "xs": [1, MAX + 1]}, HOST_OK, "xs[1]"),
    ("env", "o", {**ENV_OK, "o": MIN - 1}, HOST_OK, None),
    ("config", "lim", ENV_OK, {"C": {"lim": {"cap": MAX + 1}, "m": {}}},
     "lim.cap"),
    ("config", "m", ENV_OK, {"C": {"lim": {"cap": 1}, "m": {"a": MIN - 1}}},
     "m[entry 0]"),
]


def _ir() -> dict:
    return compile_source(APP, "app_4034.rvl")


def _preflight(env: dict, host: dict) -> str | None:
    """What `revl run` checks before the plan and before any runtime."""
    ir = _ir()
    problem = _env_contract_problem(ir, env, host)
    if problem is not None:
        return problem
    try:
        configure_rows_from_host(ir, host, "<--config>", required=False)
    except RevlError as exc:
        return str(exc)
    return None


def test_the_bounds_are_admitted_top_level_and_nested():
    assert _preflight(ENV_OK, HOST_OK) is None


@pytest.mark.parametrize("door,field,env,host,path", REFUSED)
def test_an_int_past_the_range_is_refused_naming_field_and_range(
        door, field, env, host, path):
    problem = _preflight(env, host)
    assert problem is not None
    assert f"{field}" in problem and RANGE in problem, problem
    if path is not None:
        assert f"`{path}`" in problem, problem
    for v in (MAX + 1, MIN - 1):
        assert str(v) not in problem.replace(RANGE, ""), \
            "a refusal never echoes the value"


def test_a_config_default_past_the_range_is_refused_at_compile():
    src = APP.replace("o: Opt[Int] = 1", f"o: Opt[Int] = {MAX + 1}")
    with pytest.raises(RevlError) as err:
        compile_source(src, "app_4034.rvl")
    assert "config field `o` default" in str(err.value)
    assert "outside the 64-bit range" in str(err.value)
    compile_source(APP.replace("o: Opt[Int] = 1", f"o: Opt[Int] = {MIN}"),
                   "app_4034.rvl")


DEEP = """\
type Node = { v: Int, next: Opt[Node] }
type Box[T] = { v: T }
type Shape = Point(Int) | Empty
"""


@pytest.mark.parametrize("declared,value,path", [
    ("Node", {"v": 1, "next": {"v": 1, "next": {"v": MAX + 1}}},
     "n.next.next.v"),
    ("Box[Int]", {"v": MIN - 1}, "n.v"),
    ("Box[List[Int]]", {"v": [1, MAX + 1]}, "n.v[1]"),
    ("Shape", {"$kind": "Point", "$value": MAX + 1}, "n.Point"),
    ("Secret[Int]", MIN - 1, "n"),
])
def test_every_depth_is_walked(declared, value, path):
    from revl.composition import int_range_escape
    types = compile_source(DEEP, "deep_4034.rvl")["types"]
    assert int_range_escape(value, declared, "n", types) == path
    # the bounds themselves pass at the same depth
    ok = json.loads(json.dumps(value).replace(str(MAX + 1), str(MAX))
                    .replace(str(MIN - 1), str(MIN)))
    assert int_range_escape(ok, declared, "n", types) is None


def test_the_mcp_load_seam_refuses_the_same_boot_value():
    from revl.mcp.session import Session, SessionError
    ir = _ir()
    boot = next(c for c in ir["components"] if c.get("boot"))
    with pytest.raises(SessionError) as err:
        Session._enforce_environment_contract(
            None, ir, {boot["name"]: {**ENV_OK, "xs": [MIN - 1]}})
    assert "`xs[0]`" in str(err.value) and RANGE in str(err.value)


# ----------------------------------------------------------- boot, per tier

_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",")
             if t.strip()}


def _need_tier(tier: str) -> None:
    reason = None
    if tier == "ts":
        if shutil.which("node") is None:
            reason = "node is not on PATH"
        elif not (ROOT / "backends" / "typescript" / "node_modules" / "cordis").is_dir():
            reason = "cordis-ts is not installed (cd backends/typescript && npm ci)"
    elif importlib.util.find_spec("cordis") is None:
        reason = "the cordis-py runtime is not installed (sh backends/python/setup.sh)"
    if reason is None:
        return
    if tier in _REQUIRED:
        pytest.fail(f"REVL_REQUIRE_TIERS names {tier}, but {reason}")
    pytest.skip(reason)


def _boot(tier: str, tmp_path: Path, env: dict, host: dict):
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    env_file = tmp_path / "boot.toml"
    env_file.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in env.items()),
                        encoding="utf-8")
    host_file = tmp_path / "host.json"
    host_file.write_text(json.dumps(host), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "run", str(app), "--backend", tier,
         "--once", "--env", str(env_file), "--config", str(host_file)],
        capture_output=True, text=True, timeout=600, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    return proc.returncode, proc.stdout + proc.stderr


@pytest.mark.parametrize("tier", ["py", "ts"])
def test_the_bounds_boot_on_every_tier(tier, tmp_path):
    _need_tier(tier)
    env, host = (ENV_OK, HOST_OK) if tier == "py" else (ENV_OK_TS, HOST_OK_TS)
    rc, out = _boot(tier, tmp_path, env, host)
    assert rc == 0, out
    assert "outside" not in out, out


@pytest.mark.parametrize("tier", ["py", "ts"])
@pytest.mark.parametrize("env,host,field", [
    ({**ENV_OK, "big": MAX + 1}, HOST_OK, '"big" is declared Int'),
    ({**ENV_OK, "xs": [MIN - 1]}, HOST_OK, '"xs" is declared List[Int]'),
    (ENV_OK, {"C": {"lim": {"cap": MAX + 1}, "m": {}}},
     "config field `lim` of component `C`"),
])
def test_a_value_past_the_range_never_boots_on_any_tier(tier, env, host, field,
                                                       tmp_path):
    _need_tier(tier)
    rc, out = _boot(tier, tmp_path, env, host)
    assert rc != 0, out
    assert field in out and RANGE in out, out
    assert "stage: config" in out, out

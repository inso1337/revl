"""An `Int` config value past 2^53 boots exact on the ts tier, and one outside
the 64-bit `Int` range is refused before boot on every tier.

WHAT WAS WRONG. A host-supplied config value reaches a node process as JSON
text in the placement spec, and the runner read it with plain `JSON.parse`,
which rounds an integer literal past 2^53 to a double. An `Int` config field
given 2^53 + 1 therefore booted on ts with 9007199254740992 while the py tier
kept 9007199254740993 exact — the same input, two values, no refusal. A value
outside the 64-bit `Int` range (10^26, say) was worse: py seated it exact
(python is arbitrary precision) and ts booted a rounded double that was not
even a legal `Int`, so the tiers disagreed about what the same text means.

WHAT HAPPENS NOW. The runner reads the spec with `bridge.ts`'s `parseWire`
(issue #1566's exact read): every integer literal stays exact, past 2^53 as a
`bigint`, which is what this tier's `Int` is. And because `Int` is 64-bit
two's complement on every tier (docs/arithmetic.md), a host value outside
[-2^63, 2^63-1] is refused BEFORE boot — at the same preflights that refuse an
out-of-bound value today — with a sentence that names the field and the range
and never echoes the value (a config field may be a credential). The doors:
the `--env` file (`run._contract_violations`), the host config table
(`composition._check_config` / `unfit_config`, which the placement tables, the
watch reload and the swap re-admission also ask), so py and ts refuse or boot
with one value from one input.

The end-to-end tests boot the same composition on py and ts through a
placement with probes, the way tests/test_ts_seam_int_1566.py observes a
cross-tier value. A boot component cannot take a `--config` table (item 350's
one-door rule), so the config-table door is exercised on an ordinary
component — through the placement's `[config.X]` table, which is the table
that reaches a node process spec, and through the `--config` CLI flag in a
single-process run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_source  # noqa: E402
from revl.composition import (INT64_RANGE_TEXT, configure_rows_from_host,  # noqa: E402
                              int_out_of_range, unfit_config)
from revl.errors import RevlError  # noqa: E402
from revl.run import _env_contract_problem  # noqa: E402

#: 2^53 + 1: the first integer a JS `number` cannot hold.
BIG = 9007199254740993
#: 2^63 - 1: the largest `Int` every tier agrees on.
I64_MAX = 9223372036854775807
#: 10^26: past the 64-bit `Int` range entirely.
HUGE = 10 ** 26

BOOT_APP = """
service Env {
  fn big() -> Int
}

boot component HarnessBoot provides env: Env {
  config {
    big: Int,
  }

  provide env {
    fn big() = config.big
  }
}
"""

PLAIN_APP = """
service Env2 {
  fn big() -> Int
}

component Ordinary provides env2: Env2 {
  config {
    big: Int,
  }

  provide env2 {
    fn big() = config.big
  }
}
"""

BOTH_APP = BOOT_APP + "\n" + PLAIN_APP

_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",") if t.strip()}


def _need(tier: str, reason: str | None) -> None:
    if reason is None:
        return
    if tier in _REQUIRED:
        pytest.fail(f"REVL_REQUIRE_TIERS names {tier}, but {reason}")
    pytest.skip(reason)


def _need_node() -> None:
    reason = None
    if shutil.which("node") is None:
        reason = "node is not on PATH"
    elif not (ROOT / "backends" / "typescript" / "node_modules" / "cordis").is_dir():
        reason = "cordis-ts is not installed (cd backends/typescript && npm ci)"
    _need("ts", reason)


def _need_py() -> None:
    reason = None
    if importlib.util.find_spec("cordis") is None:
        reason = "the cordis-py runtime is not installed (sh backends/python/setup.sh)"
    _need("py", reason)


def _need_backend(backend: str) -> None:
    if backend == "py":
        _need_py()
    else:
        _need_node()


def _run_cli(args, cwd) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", *args],
        capture_output=True, text=True, timeout=600, cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})


def _placement_run(tmp_path, app_source, backend, value, *, env_door=True,
                   table_door=True):
    """Boot `app_source` on one tier with `value` at the chosen doors.

    Returns (returncode, output). The env door seats the boot component's
    `big` through `--env`; the table door seats the ordinary component's
    `big` through the placement's `[config.Ordinary]` table. Each door needs
    its own component in the source, so a single-door run takes the
    single-component app.
    """
    app = tmp_path / "app.rvl"
    app.write_text(app_source, encoding="utf-8")
    components = []
    probes = []
    if env_door:
        components.append("HarnessBoot")
        probes.append("env.big()")
    if table_door:
        components.append("Ordinary")
        probes.append("env2.big()")
    toml = (f'[processes.main]\nbackend = "{backend}"\n'
            f"components = {json.dumps(components)}\n"
            f"probe = {json.dumps(probes)}\n")
    if table_door:
        toml += f"\n[config.Ordinary]\nbig = {value}\n"
    plc = tmp_path / "app.toml"
    plc.write_text(toml, encoding="utf-8")
    args = [str(app), "--placement", str(plc), "--once"]
    if env_door:
        env = tmp_path / "env.toml"
        env.write_text(f"big = {value}\n", encoding="utf-8")
        args += ["--env", str(env)]
    proc = _run_cli(args, tmp_path)
    return proc.returncode, proc.stdout + proc.stderr


def _probe_results(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\[\w+\] probe\s*\|\s*(.+?)\s*\|\s*(.*)$", line)
        if m:
            value = m.group(2)
            out[m.group(1)] = value[3:] if value.startswith("=> ") else value
    return out


# ----------------------------------------------------------- preflight units


def _boot_ir():
    return compile_source(BOOT_APP, "boot.rvl")


def test_env_door_refuses_an_int_outside_the_i64_range():
    ir = _boot_ir()
    for value in (2 ** 63, -(2 ** 63) - 1, HUGE):
        problem = _env_contract_problem(ir, {"big": value}, {})
        assert problem is not None, value
        assert '"big"' in problem
        assert INT64_RANGE_TEXT in problem
        # never the value: a contract field may be a credential. (2^63's own
        # digits appear inside the range text as the lower bound, so the
        # no-echo assert is made on HUGE, whose digits appear nowhere.)
        if value == HUGE:
            assert str(value) not in problem


def test_env_door_accepts_an_int_inside_the_i64_range():
    ir = _boot_ir()
    for value in (BIG, I64_MAX, -(2 ** 63), 0, 41):
        assert _env_contract_problem(ir, {"big": value}, {}) is None, value


def test_host_table_refuses_an_int_outside_the_i64_range():
    document = {"components": [{"name": "C", "config": [{"name": "big", "type": "Int"}]}],
                "externs": [{"name": "E", "config": [{"name": "big", "type": "Int"}]}]}
    for unit in ("C", "E"):
        refusal = unfit_config(document, {unit: {"big": HUGE}}, "<test>")
        assert refusal is not None, unit
        text = str(refusal)
        assert f"`{unit}`" in text and "`big`" in text
        assert INT64_RANGE_TEXT in text
        assert str(HUGE) not in text
    assert unfit_config(document, {"C": {"big": BIG}}, "<test>") is None


def test_configure_rows_from_host_refuses_an_int_outside_the_i64_range():
    ir = compile_source(PLAIN_APP, "plain.rvl")
    with pytest.raises(RevlError) as caught:
        configure_rows_from_host(ir, {"Ordinary": {"big": HUGE}}, "<test>")
    text = str(caught.value)
    assert "`big`" in text and "`Ordinary`" in text
    assert INT64_RANGE_TEXT in text
    assert str(HUGE) not in text
    # in range passes through untouched
    assert configure_rows_from_host(ir, {"Ordinary": {"big": BIG}}, "<test>") is not None


def test_int_out_of_range_helper_edges():
    assert int_out_of_range(2 ** 63, "Int")
    assert int_out_of_range(HUGE, "Opt[Int]")  # wrappers unwrap like config_misfit
    assert not int_out_of_range(I64_MAX, "Int")
    assert not int_out_of_range(-(2 ** 63), "Int")
    assert not int_out_of_range(True, "Int")  # bool is not an Int value
    assert not int_out_of_range(2 ** 40, "Int32")  # Int32 is a separate contract
    assert not int_out_of_range("x", "Int")
    assert not int_out_of_range(2 ** 63, "Str")
    assert not int_out_of_range(2 ** 63, None)


# ------------------------------------------------------------- end to end


@pytest.mark.parametrize("backend", ["py", "node"])
def test_an_int_past_2_53_boots_exact_on_both_tiers(tmp_path, backend):
    """2^53 + 1 and 2^63 - 1 arrive exact through the env file and the
    config table: the probes print the same digits on py and ts."""
    _need_backend(backend)
    for value in (BIG, I64_MAX):
        rc, out = _placement_run(tmp_path, BOTH_APP, backend, value)
        assert rc == 0, out
        got = _probe_results(out)
        assert got.get("env.big()") == str(value), out
        assert got.get("env2.big()") == str(value), out


@pytest.mark.parametrize("backend", ["py", "node"])
@pytest.mark.parametrize("door", ["env", "table"])
def test_an_int_outside_the_i64_range_is_refused_before_boot(tmp_path, backend, door):
    """10^26 and 2^63 refuse on both tiers, naming the field and the range,
    before any process boots — through the env file and the config table."""
    _need_backend(backend)
    env_door, table_door = door == "env", door == "table"
    app_source = BOOT_APP if env_door else PLAIN_APP
    for value in (HUGE, 2 ** 63):
        rc, out = _placement_run(tmp_path, app_source, backend, value,
                                 env_door=env_door, table_door=table_door)
        assert rc != 0, out
        assert "outside the 64-bit Int range" in out, out
        assert INT64_RANGE_TEXT in out, out
        assert "big" in out, out
        if value == HUGE:
            # never the value (2^63's digits sit inside the range text)
            assert str(value) not in out, out
        assert "| UP" not in out, out  # nothing booted


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_the_config_cli_flag_door_agrees_on_both_tiers(tmp_path, backend):
    """The `--config` CLI flag (single-process run): 2^53 + 1 boots on both
    tiers, 10^26 is refused before boot on both, with one sentence."""
    _need_backend(backend)
    app = tmp_path / "plain.rvl"
    app.write_text(PLAIN_APP, encoding="utf-8")
    ok = tmp_path / "ok.toml"
    ok.write_text(f"[Ordinary]\nbig = {BIG}\n", encoding="utf-8")
    proc = _run_cli([str(app), "--backend", backend, "--once",
                     "--config", str(ok)], tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    bad = tmp_path / "bad.toml"
    bad.write_text(f"[Ordinary]\nbig = {HUGE}\n", encoding="utf-8")
    proc = _run_cli([str(app), "--backend", backend, "--once",
                     "--config", str(bad)], tmp_path)
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, out
    assert "outside the 64-bit Int range" in out, out
    assert INT64_RANGE_TEXT in out, out
    assert str(HUGE) not in out, out

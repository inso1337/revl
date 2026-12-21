"""An `Int` boot config value boots with the same value on py and ts (#4017).

The ts tier's `Int` is a `bigint` (docs/arithmetic.md). The node runner's spec
reaches it through JSON.parse, which made an `Int` config value a JS `number`:
rounded past 2^53 (`10^26` booted as `1e+26`), and not a `bigint` below it
either. py keeps the value exact. The spec now carries each `Int` config
value's decimal text (`intConfig`) and the runner rebuilds the field with
`BigInt`, so the value arrives exact by its declared type.

The component's activation refuses to boot unless the value it received is
the one given, so a tier that boots with a different value fails the load.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402

APP = """\
service Env { fn ok() -> Int }

boot component B provides env: Env {
  config { small: Int, big: Int, ratio: Float = 1.0 }
  if (config.small != 9007199254740993) {
    fail "small is not 2^53 + 1"
  }
  if (config.big / 1000000000000 != 100000000000000) {
    fail "big is not 10^26"
  }
  provide env { fn ok() = 1 }
}
"""

ENV = "small = 9007199254740993\nbig = 100000000000000000000000000\nratio = 3\n"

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


def test_int_config_text_lists_only_int_fields_as_exact_text():
    from revl.placement import int_config_text
    ir = compile_source(APP, "boot_4017.rvl")
    config = {"B": {"small": 9007199254740993, "big": 10 ** 26, "ratio": 3}}
    assert int_config_text(ir, config) == {
        "B": {"small": "9007199254740993", "big": str(10 ** 26)}}


@pytest.mark.parametrize("tier", ["py", "ts"])
def test_env_file_int_past_2_53_boots_exact(tier, tmp_path):
    _need_tier(tier)
    app = tmp_path / "app.rvl"
    app.write_text(APP, encoding="utf-8")
    env = tmp_path / "boot.toml"
    env.write_text(ENV, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "revl", "run", str(app), "--backend", tier,
         "--once", "--env", str(env)],
        capture_output=True, text=True, timeout=600, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "is not" not in out, out
    assert "load error" not in out, out

"""`revl run --placement --env FILE` boots each process with the `--env` values
(#4035).

The conductor built every process's spec from the placement's own `[config]`
table and never read `--env`, so a boot component's required field that only
the env file sets failed its load with `missing required config field`. The
values now go through the single-process run's own checks and merge, and reach
the process that hosts the boot component and no other.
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

from revl import placement as placement_mod  # noqa: E402
from revl.run import _env_seating  # noqa: E402

APP = """\
service Env { fn name() -> Str }
service Other { fn name() -> Str }

boot component B provides env: Env {
  config { greeting: Str in ["from-env", "other"], token: Secret[Str] }
  provide env { fn name() = config.greeting }
}

component C requires env: Env provides other: Other {
  provide other { fn name() = env.name() }
}
"""
TOKEN = "tok-4035-do-not-echo"
ENV = {"greeting": "from-env", "token": TOKEN}


def _need(*tiers: str) -> None:
    if "py" in tiers and importlib.util.find_spec("cordis") is None:
        pytest.skip("cordis-py is not installed (sh backends/python/setup.sh)")
    if "ts" in tiers:
        if shutil.which("node") is None:
            pytest.skip("node is not on PATH")
        if not (ROOT / "backends/typescript/node_modules/cordis").is_dir():
            pytest.skip("cordis-ts is not installed (npm ci in backends/typescript)")


def _write(tmp_path: Path, env: dict, first="py", second="py",
           config: dict | None = None) -> tuple[str, str, str]:
    app, place, env_file = (tmp_path / n for n in ("app.rvl", "p.json", "env.json"))
    app.write_text(APP, encoding="utf-8")
    env_file.write_text(json.dumps(env), encoding="utf-8")
    place.write_text(json.dumps({
        "processes": {
            "a": {"backend": first, "components": ["B"], "probe": ["env.name()"]},
            "b": {"backend": second, "components": ["C"]},
        },
        "config": config or {},
    }), encoding="utf-8")
    return str(app), str(place), str(env_file)


def _run(tmp_path: Path, env: dict, first="py", second="py",
         config: dict | None = None) -> subprocess.CompletedProcess:
    app, place, env_file = _write(tmp_path, env, first, second, config)
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", app, "--placement", place,
         "--env", env_file, "--once"],
        capture_output=True, text=True, timeout=180, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})


@pytest.mark.parametrize("first,second", [
    ("ts", "ts"), ("ts", "py"), ("py", "ts"), ("py", "py")])
def test_a_required_field_only_the_env_file_sets_boots(tmp_path, first, second):
    _need(first, second)
    done = _run(tmp_path, ENV, first, second)
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "missing required config field" not in out
    # probed in the hosting process: a call from the other one also races the
    # provider's startup, which is not what this test is about
    assert any("probe | env.name()" in line and "from-env" in line
               for line in out.splitlines()), out
    assert TOKEN not in out


class _Captured(Exception):
    pass


def test_only_the_process_hosting_the_boot_component_gets_the_values(
        tmp_path, monkeypatch):
    """Read off the spec files the conductor writes, which are all a process
    receives; the launch itself is stubbed, so no runtime is needed."""
    app, place, env_file = _write(tmp_path, ENV)
    specs: dict = {}
    argvs: list = []

    class _Popen:
        def __init__(self, cmd, *args, **kwargs):
            argvs.append(cmd)
            spec = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
            specs[spec["name"]] = spec
            if len(specs) == 2:
                raise _Captured
            self.pid, self.returncode = 0, 0
            self.stdin, self.stdout, self.stderr = None, [], None

    monkeypatch.setattr(placement_mod, "_preflight", lambda *a, **k: None)
    monkeypatch.setattr(placement_mod.subprocess, "Popen", _Popen)
    with pytest.raises(_Captured):
        placement_mod.run_placement([app], place, once=True,
                                    seat_env=_env_seating(env_file))
    assert specs["a"]["config"] == {"B": ENV}
    assert TOKEN not in json.dumps(specs["b"])
    assert TOKEN not in json.dumps(argvs)


@pytest.mark.parametrize("env,config,needle", [
    ({**ENV, "typo": "x"}, None, 'does not declare "typo"'),
    ({**ENV, "greeting": "nope-4035"}, None, 'in ["from-env", "other"]'),
    (ENV, {"B": {"greeting": "other"}}, "arrive through --env"),
])
def test_the_environment_contract_refuses_before_any_process(
        tmp_path, monkeypatch, capsys, env, config, needle):
    monkeypatch.setattr(placement_mod, "_preflight", lambda *a, **k: None)
    monkeypatch.setattr(placement_mod.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("a process was spawned"))
    app, place, env_file = _write(tmp_path, env, config=config)
    assert placement_mod.run_placement([app], place, once=True,
                                       seat_env=_env_seating(env_file)) == 1
    err = capsys.readouterr().err
    assert needle in err
    assert TOKEN not in err and "nope-4035" not in err

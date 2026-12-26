"""`revl run --placement` applies the config checks a single `revl run`
applies (issue #4186).

The conductor read only the placement file's own `[config]` table and ran
none of the single run's config preflights, so four gaps opened, each pinned
here against its single-run counterpart:

1. `--placement --config FILE` silently dropped the file — a component that
   needed a value failed its load inside a child and the run exited 0. The
   pair is now refused up front, naming the placement file's own `[config]`
   table as the door (a placement cuts each process only its own components'
   tables, so one host-wide file has no meaning there).
2. Missing required config failed the component's load inside a child and
   the run still exited 0; a single run refuses with exit 1. The conductor
   now runs the required-config preflight before anything spawns — with
   `--env` this is the environment contract's missing-variable rule, which
   docs/environment-binding.md lists among the rules a placement applies.
3. A value outside its declared bound in the placement's own
   `[config.<boot>]` table booted and was served; the single run refuses the
   same table. Without `--env` that table is the environment door, so its
   values now take the contract's rules (undeclared key, wrong type, bound).
4. With `--env`, a `[config.<boot>]` table was refused with "arrive through
   --env, not --config" although no `--config` was given; the refusal now
   names the placement file's `[config.<boot>]` table.

The refusal cases are conductor-side and run before any runtime is probed,
so they are parametrized over the py and ts backends without needing either
runtime; the boot cases skip when a runtime is missing.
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

PLAIN = """\
service Env { fn name() -> Str }

component C provides env: Env {
  config { greeting: Str }
  provide env { fn name() = config.greeting }
}
"""

BOOT = """\
service Env { fn name() -> Str }

boot component B provides env: Env {
  config { greeting: Str in ["from-env", "other"], token: Secret[Str] }
  provide env { fn name() = config.greeting }
}
"""

BOUND = 'in ["from-env", "other"]'
OUT_OF_BOUND = "nope-4186"
TOKEN = "tok-4186-do-not-echo"


def _need(*tiers: str) -> None:
    if "py" in tiers and importlib.util.find_spec("cordis") is None:
        pytest.skip("cordis-py is not installed (sh backends/python/setup.sh)")
    if "ts" in tiers:
        if shutil.which("node") is None:
            pytest.skip("node is not on PATH")
        if not (ROOT / "backends/typescript/node_modules/cordis").is_dir():
            pytest.skip("cordis-ts is not installed (npm ci in backends/typescript)")


def _write(tmp_path: Path, app: str, component: str, backend: str = "py",
           config: dict | None = None) -> tuple[str, str]:
    app_file = tmp_path / "app.rvl"
    app_file.write_text(app, encoding="utf-8")
    place = tmp_path / "place.json"
    place.write_text(json.dumps({
        "processes": {"a": {"backend": backend, "components": [component],
                             "probe": ["env.name()"]}},
        "config": config or {},
    }), encoding="utf-8")
    return str(app_file), str(place)


def _cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", *args],
        capture_output=True, text=True, timeout=180, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")})


# ── item 1: `--config` is refused with `--placement`, not silently dropped ──

@pytest.mark.parametrize("backend", ["py", "ts"])
def test_config_flag_refused_with_placement(tmp_path, backend):
    app, place = _write(tmp_path, PLAIN, "C", backend)
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"C": {"greeting": "hello-4186"}}), encoding="utf-8")
    done = _cli(tmp_path, app, "--placement", place, "--config", str(cfg), "--once")
    assert done.returncode == 2, done.stdout + done.stderr
    assert "mutually exclusive" in done.stderr
    assert "[config]" in done.stderr
    # nothing was spawned: the refusal precedes the placement read
    assert done.stdout == ""


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_the_same_config_file_is_accepted_by_a_single_run(tmp_path, backend):
    """The comparison case: the single run takes the very file the placement
    run refuses, and plans the boot with the value seated."""
    app, _ = _write(tmp_path, PLAIN, "C", backend)
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"C": {"greeting": "hello-4186"}}), encoding="utf-8")
    done = _cli(tmp_path, app, "--backend", backend, "--config", str(cfg), "--plan")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "hello-4186" in done.stdout


# ── item 2: missing required config is refused before anything boots ──

@pytest.mark.parametrize("backend", ["py", "ts"])
def test_missing_required_config_refused_before_any_process(tmp_path, backend):
    app, place = _write(tmp_path, PLAIN, "C", backend)
    done = _cli(tmp_path, app, "--placement", place, "--once")
    assert done.returncode == 1, done.stdout + done.stderr
    assert 'C is missing required config "greeting"' in done.stderr
    # the placement file's own table is named as the door, not --config
    assert "[config.<component>]" in done.stderr
    assert "--config <file>" not in done.stderr
    # refused in the conductor: no process was spawned, no trace was printed
    assert done.stdout == ""


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_missing_required_config_single_run_comparison(tmp_path, backend):
    """The single run refuses the same composition with the same field named."""
    app, _ = _write(tmp_path, PLAIN, "C", backend)
    done = _cli(tmp_path, app, "--backend", backend, "--once")
    assert done.returncode == 1, done.stdout + done.stderr
    assert 'C is missing required config "greeting"' in done.stderr


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_missing_env_variable_refused_before_any_process(tmp_path, backend):
    """With `--env`, a missing required contract field is the contract's
    missing-variable rule — rule 3, which docs/environment-binding.md lists
    among the rules a placement applies."""
    app, place = _write(tmp_path, BOOT, "B", backend)
    env = tmp_path / "env.json"
    env.write_text(json.dumps({"greeting": "from-env"}), encoding="utf-8")
    done = _cli(tmp_path, app, "--placement", place, "--env", str(env), "--once")
    assert done.returncode == 1, done.stdout + done.stderr
    assert 'B is missing required --env "token"' in done.stderr
    assert done.stdout == ""
    single = _cli(tmp_path, app, "--backend", backend, "--env", str(env), "--once")
    assert single.returncode == 1, single.stdout + single.stderr
    assert 'B is missing required --env "token"' in single.stderr


# ── item 3: the placement's own `[config.<boot>]` table takes the contract's rules ──

@pytest.mark.parametrize("backend", ["py", "ts"])
def test_out_of_bound_value_in_placement_config_table_refused(tmp_path, backend):
    app, place = _write(tmp_path, BOOT, "B", backend,
                         config={"B": {"greeting": OUT_OF_BOUND, "token": TOKEN}})
    done = _cli(tmp_path, app, "--placement", place, "--once")
    assert done.returncode == 1, done.stdout + done.stderr
    assert BOUND in done.stderr
    # a bound diagnostic never echoes the injected value
    assert OUT_OF_BOUND not in done.stderr
    assert TOKEN not in done.stderr
    assert done.stdout == ""


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_undeclared_key_in_placement_config_table_refused(tmp_path, backend):
    """Rule 2 (no silent arrival) holds at the placement's own door too."""
    app, place = _write(tmp_path, BOOT, "B", backend,
                         config={"B": {"greeting": "other", "token": TOKEN,
                                       "typo": "x"}})
    done = _cli(tmp_path, app, "--placement", place, "--once")
    assert done.returncode == 1, done.stdout + done.stderr
    assert 'does not declare "typo"' in done.stderr
    assert done.stdout == ""


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_the_same_table_is_refused_by_a_single_run(tmp_path, backend):
    """The comparison case: a single run refuses a `--config` table naming the
    boot component outright (rule 1, one door)."""
    app, _ = _write(tmp_path, BOOT, "B", backend)
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"B": {"greeting": OUT_OF_BOUND, "token": TOKEN}}),
                   encoding="utf-8")
    done = _cli(tmp_path, app, "--backend", backend, "--config", str(cfg), "--once")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "arrive through --env, not --config" in done.stderr


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_in_bound_placement_config_table_still_boots(tmp_path, backend):
    """The documented behavior is preserved: without `--env` the placement's
    own `[config.<boot>]` table is read — an in-bound value boots and is
    served (docs/environment-binding.md)."""
    _need(backend)
    app, place = _write(tmp_path, BOOT, "B", backend,
                         config={"B": {"greeting": "other", "token": TOKEN}})
    done = _cli(tmp_path, app, "--placement", place, "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert any("probe | env.name()" in line and "other" in line
               for line in out.splitlines()), out
    assert TOKEN not in out


# ── item 4: the rule-1 refusal names the door that was actually used ──

@pytest.mark.parametrize("backend", ["py", "ts"])
def test_env_and_placement_config_table_refusal_names_the_placement_table(
        tmp_path, backend):
    app, place = _write(tmp_path, BOOT, "B", backend,
                         config={"B": {"greeting": "other", "token": TOKEN}})
    env = tmp_path / "env.json"
    env.write_text(json.dumps({"greeting": "from-env", "token": TOKEN}),
                   encoding="utf-8")
    done = _cli(tmp_path, app, "--placement", place, "--env", str(env), "--once")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "the placement file's [config.B] table" in done.stderr
    # no `--config` was given, so the refusal must not name one
    assert "not --config" not in done.stderr
    assert TOKEN not in done.stderr
    assert done.stdout == ""


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_env_only_placement_still_boots(tmp_path, backend):
    """The #4035 flow is unchanged: `--env` alone seats the values in the
    process hosting the boot component."""
    _need(backend)
    app, place = _write(tmp_path, BOOT, "B", backend)
    env = tmp_path / "env.json"
    env.write_text(json.dumps({"greeting": "from-env", "token": TOKEN}),
                   encoding="utf-8")
    done = _cli(tmp_path, app, "--placement", place, "--env", str(env), "--once")
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert any("probe | env.name()" in line and "from-env" in line
               for line in out.splitlines()), out
    assert TOKEN not in out


# ── bonus pin from the issue: a swap of a placement started with `--env` ──

SWAP_APP = """\
service Env { async fn name() -> Str }
service Other { async fn name() -> Str }

boot component B provides env: Env {
  config { greeting: Str in ["from-env", "other"], token: Secret[Str] }
  provide env { async fn name() = config.greeting }
}

component C requires env: Env provides other: Other {
  provide other { async fn name() = env.name() }
}
"""


def test_swap_successor_keeps_the_env_seated_config(tmp_path, monkeypatch, capsys):
    """A component of a placement started with `--env` can be swapped, and the
    successor's spec is cut from the same seated config map: the env values
    reach the successor hosting the boot component and no other process. It
    works today; nothing pinned it (issue #4186)."""
    import builtins

    from test_placement_swap_successor_boot_2445 import _Child, _FastClock

    from revl import placement as placement_mod
    from revl.run import _env_seating, _placement_config_preflight

    env_values = {"greeting": "from-env", "token": TOKEN}
    app = tmp_path / "app.rvl"
    app.write_text(SWAP_APP, encoding="utf-8")
    place = tmp_path / "place.json"
    place.write_text(json.dumps({"processes": {
        "a": {"backend": "py", "components": ["B"]},
        "b": {"backend": "py", "components": ["C"]},
    }}), encoding="utf-8")
    env = tmp_path / "env.json"
    env.write_text(json.dumps(env_values), encoding="utf-8")

    specs: dict = {}

    def fake_popen(cmd, **kwargs):
        spec = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
        specs[spec["name"]] = spec
        return _Child(spec["name"])

    monkeypatch.setattr(placement_mod, "_cordis_py_installed", lambda: True)
    monkeypatch.setattr(placement_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(placement_mod, "_interactive", lambda: True)
    feed = iter(["swap B --to py", ":q"])

    def fake_input(prompt=""):
        try:
            return next(feed)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr(builtins, "input", fake_input)
    monkeypatch.setattr(placement_mod, "time", _FastClock())

    rc = placement_mod.run_placement(
        [str(app)], str(place), once=False,
        seat_env=_env_seating(str(env)),
        config_preflight=_placement_config_preflight(str(env)))
    captured = capsys.readouterr()
    assert rc == 0, captured.out + captured.err
    successor = specs.get("B__t1")
    assert successor is not None, sorted(specs)
    # F4 cut from the seated map: the successor hosts B alone, so it gets B's
    # env-seated table — and the consumer process never sees it
    assert successor["config"] == {"B": env_values}
    assert specs["b"]["config"] == {}
    assert TOKEN not in json.dumps(specs["b"])
    assert TOKEN not in captured.out + captured.err

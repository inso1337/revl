"""Issue #3767 part 1: a program takes its own command-line flags.

A boot component's config field may be declared `from arg "--flag"` (the
clause lands with #3506). Everything after `--` on `revl run` and `revl serve`
is the program's: `--name value`, `--name=value` and a bare `--flag` for a
`Bool` fill the declared fields, typed and bounded like any contract field, and
a flag that is not given leaves its field at the default. An unknown flag is
refused before boot with a sentence naming the declared flags, `-- --help`
lists them, a field may not arrive both from its flag and from the `--env`
file, and a `Secret[T]` field may never be read from a flag.

The helpers are tested in process; the doors (`revl run` on the py and ts
tiers, `revl serve`) run as subprocesses of the `revl` this test imported.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import revl
from revl.compiler import compile_source
from revl.errors import RevlError
from revl.run import (
    _env_contract_problem, _merge_env, _read_program_flags, _wants_program_help,
)

SRC = Path(revl.__file__).resolve().parents[1]
ROOT = SRC.parent


def _child_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(SRC), os.environ.get("PYTHONPATH", "")) if p)
    # the ts tier needs a node that runs .ts
    env["PATH"] = os.pathsep.join(
        p for p in ("/opt/homebrew/bin", env.get("PATH", "")) if p)
    return env


LAUNCH = """
service Env { fn profile() -> Str }

boot component Launch provides env: Env {
  config {
    profile: Str in ["dev", "prod"] = "dev" from arg "--profile",
    verbose: Bool = false from arg "--verbose",
    port: Int in [1..65535] = 8080 from arg "--port",
    region: Str = "eu",
  }
  provide env { fn profile() = config.profile }
}
"""

# The same contract with a boot-time effect that prints the values the
# running component holds, on both the py and the ts tier.
ANNOUNCE = """
extern pure fn quiet(h: Shown)
  = @py { return None }
  = @ts { return }

extern acquire fn announce(profile: Str, port: Int, verbose: Bool) -> Shown undo quiet(result)
  = @py {
    import sys
    sys.stdout.write(f"FLAGS profile={profile} port={port} verbose={str(verbose).lower()}\\n")
    sys.stdout.flush()
    return 1
  }
  = @ts {
    process.stdout.write(`FLAGS profile=${profile} port=${port} verbose=${verbose}\\n`)
    return 1n
  }

service Env { fn profile() -> Str }

boot component Launch provides env: Env {
  config {
    profile: Str in ["dev", "prod"] = "dev" from arg "--profile",
    verbose: Bool = false from arg "--verbose",
    port: Int in [1..65535] = 8080 from arg "--port",
  }
  let shown = effect announce(config.profile, config.port, config.verbose) undo quiet(shown)
  provide env { fn profile() = config.profile }
}
"""


def _ir(src: str = LAUNCH) -> dict:
    return compile_source(src, "launch.rvl")


def _boots(argv: list[str], env: dict | None = None) -> dict:
    """The values the boot component starts with after the preflight admitted
    argv: the merged table over the declared defaults, as the runtime seats
    them."""
    ir, env = _ir(), env or {}
    flags = _read_program_flags(ir, argv)
    assert _env_contract_problem(ir, env, {}, environ={},
                                 program_args=flags) is None
    merged = _merge_env(ir, env, {}, environ={}, program_args=flags)
    boot = next(c for c in ir["components"] if c.get("boot"))
    defaults = {f["name"]: f.get("default") for f in boot["config"]}
    return {**defaults, **merged.get("Launch", {})}


def _refusal(argv: list[str], src: str = LAUNCH) -> RevlError:
    with pytest.raises(RevlError) as info:
        _read_program_flags(_ir(src), argv)
    return info.value


# (1) a declared flag is read, typed, and an absent one keeps its default

def test_a_declared_flag_is_read_typed_and_the_rest_keep_their_defaults():
    table = _boots(["--profile", "prod", "--port", "9090"])
    assert table["profile"] == "prod"
    assert table["port"] == 9090 and isinstance(table["port"], int)
    assert table["verbose"] is False


def test_no_flags_leave_every_field_at_its_default():
    table = _boots([])
    assert (table["profile"], table["verbose"], table["port"]) == ("dev", False, 8080)


def test_the_equals_form_and_a_bare_bool_flag():
    table = _boots(["--profile=prod", "--verbose"])
    assert table["profile"] == "prod" and table["verbose"] is True
    assert _boots(["--verbose=false"])["verbose"] is False


def test_a_value_outside_the_bound_is_refused_like_a_file_value():
    ir = _ir()
    flags = _read_program_flags(ir, ["--profile", "staging"])
    problem = _env_contract_problem(ir, {}, {}, environ={}, program_args=flags)
    assert problem is not None and "profile" in problem


def test_a_value_that_does_not_read_as_the_type_is_refused_without_echo():
    ir = _ir()
    flags = _read_program_flags(ir, ["--port", "s3cr3t"])
    with pytest.raises(RevlError) as info:
        _env_contract_problem(ir, {}, {}, environ={}, program_args=flags)
    assert "--port" in str(info.value) and "s3cr3t" not in str(info.value)


# (2) an unknown flag is refused before boot, naming the declared flags

def test_an_unknown_flag_is_refused_naming_the_declared_flags():
    error = _refusal(["--colour", "crimson"])
    assert error.code == "CONFIG_SOURCE"
    assert "--colour" in error.plain
    for flag in ("--profile", "--verbose", "--port"):
        assert flag in error.plain
    assert "crimson" not in str(error) and "crimson" not in error.plain


def test_an_unknown_flag_on_a_program_with_none_says_so():
    src = LAUNCH.replace(' from arg "--profile"', "").replace(
        ' from arg "--verbose"', "").replace(' from arg "--port"', "")
    error = _refusal(["--profile=prod"], src)
    assert "--profile" in error.plain and "declares no flags" in error.plain
    assert "prod" not in error.plain


@pytest.mark.parametrize("argv, words", [
    (["--profile"], "needs a value"),
    (["--profile", "--verbose"], "needs a value"),
    (["--profile", "dev", "--profile", "prod"], "more than once"),
    (["prod"], "not a flag"),
    (["--verbose", "false"], "not a flag"),
])
def test_a_malformed_vector_is_refused(argv, words):
    error = _refusal(argv)
    assert error.code == "CONFIG_SOURCE"
    assert words in error.plain


def test_a_field_from_its_flag_and_the_env_file_is_refused():
    ir = _ir()
    flags = _read_program_flags(ir, ["--profile", "prod"])
    with pytest.raises(RevlError) as info:
        _env_contract_problem(ir, {"profile": "dev"}, {}, environ={},
                              program_args=flags)
    assert info.value.code == "CONFIG_SOURCE"


def test_a_field_without_a_flag_still_arrives_through_the_env_file():
    assert _boots([], env={"region": "us"})["region"] == "us"


# (3) a secret never arrives on argv

def test_a_secret_from_a_flag_is_refused_when_the_file_is_compiled():
    src = LAUNCH.replace('region: Str = "eu",',
                         'token: Secret[Str] from arg "--token",')
    with pytest.raises(RevlError) as info:
        _ir(src)
    assert info.value.code == "G-SECRET"


def _compile_refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as info:
        _ir(src)
    return info.value


# The line of the `profile` field in LAUNCH, where a flag refusal points.
PROFILE_LINE = LAUNCH.splitlines().index(
    next(line for line in LAUNCH.splitlines() if "profile: Str" in line)) + 1


@pytest.mark.parametrize("flag", ["profile", "--help", "-h", "--two words", "-p"])
def test_a_flag_name_a_command_line_cannot_carry_is_refused_when_compiled(flag):
    src = LAUNCH.replace('from arg "--profile"', f'from arg "{flag}"')
    error = _compile_refusal(src)
    assert error.code == "CONFIG_SOURCE"
    assert error.line == PROFILE_LINE
    assert "profile" in error.plain and flag in error.plain


def test_two_fields_on_one_flag_are_refused_when_compiled():
    src = LAUNCH.replace('from arg "--port"', 'from arg "--profile"')
    error = _compile_refusal(src)
    assert error.code == "CONFIG_SOURCE"
    assert "--profile" in error.plain and "port" in error.plain


def test_revl_compile_refuses_a_bad_flag_name(tmp_path):
    done = _revl(tmp_path, "compile", "APP",
                 src=LAUNCH.replace('from arg "--profile"', 'from arg "-p"'))
    assert done.returncode != 0
    assert f"launch.rvl:{PROFILE_LINE}" in done.stderr and "-p" in done.stderr


# `-h` / `--help` ask for the listing only in flag position

NOTE = LAUNCH.replace('region: Str = "eu",', 'note: Str = "" from arg "--note",')


@pytest.mark.parametrize("argv, wanted", [
    (["--help"], True),
    (["-h"], True),
    (["--note", "x", "--help"], True),
    (["--verbose", "-h"], True),
    (["--note", "-h"], False),
    (["--note=-h"], False),
    (["--note", "--help"], True),
])
def test_help_is_asked_for_only_in_flag_position(argv, wanted):
    assert _wants_program_help(_ir(NOTE), argv) is wanted


def test_a_help_word_after_a_flag_that_takes_a_value_is_its_value(tmp_path):
    done = _revl(tmp_path, "run", "APP", "--plan", "--", "--note", "-h", src=NOTE)
    assert done.returncode == 0, done.stderr
    assert "'note': '-h'" in done.stdout


# the doors: `revl run` and `revl serve`

def _revl(tmp_path, *argv: str, src: str = LAUNCH) -> subprocess.CompletedProcess:
    path = tmp_path / "launch.rvl"
    path.write_text(src, encoding="utf-8")
    argv = tuple(str(path) if a == "APP" else a for a in argv)
    return subprocess.run([sys.executable, "-m", "revl", *argv],
                          capture_output=True, text=True, cwd=tmp_path,
                          env=_child_env(), stdin=subprocess.DEVNULL)


def test_revl_run_reads_the_flags_after_the_separator(tmp_path):
    done = _revl(tmp_path, "run", "APP", "--plan", "--", "--profile", "prod",
                 "--verbose")
    assert done.returncode == 0, done.stderr
    assert "'profile': 'prod'" in done.stdout and "'verbose': True" in done.stdout


def test_revl_run_refuses_an_unknown_flag_before_boot(tmp_path):
    done = _revl(tmp_path, "run", "APP", "--once", "--", "--colour", "red")
    assert done.returncode != 0
    assert "--colour" in done.stderr and "--profile" in done.stderr
    assert "LOADING" not in done.stdout + done.stderr


def test_a_program_flag_before_the_separator_gets_a_hint(tmp_path):
    done = _revl(tmp_path, "run", "APP", "--profile", "prod")
    assert done.returncode == 2
    assert "--profile" in done.stderr and "after `--`" in done.stderr


def test_the_hint_does_not_repeat_a_value(tmp_path):
    done = _revl(tmp_path, "run", "APP", "--token", "s3cr3t", "--mode=k3y")
    assert done.returncode == 2
    assert done.stderr.count("s3cr3t") == 1 and done.stderr.count("k3y") == 1
    assert "-- --token ... --mode ..." in done.stderr


def test_a_separator_before_the_files_still_ends_revls_options(tmp_path):
    done = _revl(tmp_path, "run", "--plan", "--", "APP")
    assert done.returncode == 0, done.stderr
    assert "'profile'" not in done.stdout
    # the first `--` after a source file is the program's
    done = _revl(tmp_path, "run", "--plan", "--", "APP", "--", "--profile", "prod")
    assert done.returncode == 0, done.stderr
    assert "'profile': 'prod'" in done.stdout


def test_help_after_the_separator_lists_the_flags_and_does_not_boot(tmp_path):
    done = _revl(tmp_path, "run", "APP", "--", "--help")
    assert done.returncode == 0, done.stderr
    out = done.stdout
    for text in ("--profile", "--verbose", "--port", "Str", "Int", "Bool",
                 '"dev"', "8080", 'in ["dev", "prod"]'):
        assert text in out, text
    assert "region" not in out
    assert "LOADING" not in out


def test_revl_serve_reads_the_flags_and_refuses_an_unknown_one(tmp_path):
    done = _revl(tmp_path, "serve", "--http", "APP", "--", "--colour", "red")
    assert done.returncode != 0
    assert "--colour" in done.stderr and "--profile" in done.stderr
    # a value outside the bound proves serve reads the flag it is given
    done = _revl(tmp_path, "serve", "--http", "APP", "--", "--profile", "staging")
    assert done.returncode != 0 and "profile" in done.stderr
    done = _revl(tmp_path, "serve", "--http", "APP", "--", "--help")
    assert done.returncode == 0, done.stderr
    assert "--profile" in done.stdout


def test_the_py_tier_runs_with_the_flags(tmp_path):
    done = _revl(tmp_path, "run", "--once", "APP", "--", "--profile=prod",
                 "--port", "9090", "--verbose", src=ANNOUNCE)
    assert done.returncode == 0, done.stderr
    assert "FLAGS profile=prod port=9090 verbose=true" in done.stdout


def _ts_ready() -> bool:
    return ((ROOT / "backends" / "typescript" / "node_modules" / "cordis").exists()
            and shutil.which("node", path=_child_env()["PATH"]) is not None)


@pytest.mark.skipif(not _ts_ready(), reason="the cordis-ts runtime is not installed")
def test_the_ts_tier_runs_with_the_flags(tmp_path):
    done = _revl(tmp_path, "run", "--once", "--backend", "ts", "APP", "--",
                 "--profile", "prod", "--verbose", src=ANNOUNCE)
    assert done.returncode == 0, done.stderr
    assert "FLAGS profile=prod port=8080 verbose=true" in done.stdout

"""Issue #3506: a boot contract field read from an environment variable, and a
negated bound.

Before this, a boot component's `config {}` field was filled from one place
only, the `--env FILE` table, so a product whose operator file is a set of
process variables kept a host writer that copied them into that table. A field
may now name its source (`from env "NAME"`), with the same type, bound and
default rules and the same refusal shape, and a bound may be negated (`not
under "<prefix>"`, `not in [...]`). `in [...]` also takes a closed Int range.

Pure frontend plus the `run` preflight helpers, no runtime, except the
`revl audit` and `revl run --plan` subprocesses at the end that drive the real
door. They run the `revl` this test imported, so a PYTHONPATH pointing at
another tree measures that tree.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import revl
from revl.audit_diff import audit_report, crossings
from revl.compiler import compile_source
from revl.errors import RevlError
from revl.run import _env_contract_problem, _merge_env

# The tree whose `revl` this test imported, so the subprocesses below run the
# same compiler (a PYTHONPATH pointing at another tree is honoured).
SRC = Path(revl.__file__).resolve().parents[1]


def _child_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLOUD_")}
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(SRC), os.environ.get("PYTHONPATH", "")) if p)
    env.update(extra or {})
    return env

BOOT = """
service Env { fn port() -> Int }

boot component CloudBoot provides env: Env {
  config {
    smtp_port: Int in [1..65535] = 587 from env "CLOUD_SMTP_PORT",
    audience: Str not under "revl-sp-admin" = "user" from env "CLOUD_AUDIENCE",
    mode: Str in ["mock", "real"] = "mock",
  }
  provide env { fn port() = config.smtp_port }
}
"""

REQUIRED = """
service Env { fn port() -> Int }

boot component CloudBoot provides env: Env {
  config { smtp_port: Int from env "CLOUD_SMTP_PORT" }
  provide env { fn port() = config.smtp_port }
}
"""

SECRET = """
secret signing for net.send

extern emission[net.send] fn send(m: Str) -> Int = @py { return len(m) + len(signing) }

service Env { fn port() -> Int }

boot component CloudBoot provides env: Env {
  config { signing: Secret[Str] from env "CLOUD_SIGNING_KEY", port: Int = 1 }
  provide env { fn port() = config.port }
}
"""


def _ir(src: str) -> dict:
    return compile_source(src, "boot.rvl")


def _field(ir: dict, name: str) -> dict:
    boot = next(c for c in ir["components"] if c.get("boot"))
    return next(f for f in boot["config"] if f["name"] == name)


def _boots(ir: dict, environ: dict, env: dict | None = None) -> dict:
    """The boot component's merged table, after the preflight admitted it."""
    env = env or {}
    assert _env_contract_problem(ir, env, {}, environ=environ) is None
    return _merge_env(ir, env, {}, environ=environ)["CloudBoot"]


# (1) a field `from env` boots with that value, and the IR carries the source

def test_a_field_from_env_boots_with_the_variable_and_the_ir_carries_the_source():
    ir = _ir(BOOT)
    assert _field(ir, "smtp_port")["source"] == {"kind": "env",
                                                 "name": "CLOUD_SMTP_PORT"}
    assert "source" not in _field(ir, "mode")
    table = _boots(ir, {"CLOUD_SMTP_PORT": "2525"})
    assert table["smtp_port"] == 2525
    # an unset variable leaves the field at its default
    assert "audience" not in table


def test_only_the_declared_variables_are_read():
    ir = _ir(BOOT)
    table = _boots(ir, {"CLOUD_SMTP_PORT": "25", "mode": "real", "HOME": "/x"})
    assert set(table) == {"smtp_port"}


def test_an_unset_variable_without_a_default_refuses_naming_the_variable():
    ir = _ir(REQUIRED)
    with pytest.raises(RevlError) as caught:
        _env_contract_problem(ir, {}, {}, environ={})
    err = caught.value
    assert err.code == "CONFIG_SOURCE"
    assert "`smtp_port`" in err.message and "CLOUD_SMTP_PORT" in err.message
    assert err.plain and "CLOUD_SMTP_PORT" in err.plain


# (2) a wrongly typed variable is refused naming field and variable, never the text

def test_a_wrongly_typed_variable_is_refused_without_echoing_it():
    ir = _ir(BOOT)
    with pytest.raises(RevlError) as caught:
        _env_contract_problem(ir, {}, {}, environ={"CLOUD_SMTP_PORT": "hunter2"})
    err = caught.value
    assert err.code == "CONFIG_SOURCE"
    assert "`smtp_port`" in err.message and "CLOUD_SMTP_PORT" in err.message
    assert "hunter2" not in str(err) and "hunter2" not in (err.plain or "")


# (3) one field set by the variable and by --env FILE is refused

def test_a_field_from_env_that_also_arrives_in_the_env_file_is_refused():
    ir = _ir(BOOT)
    with pytest.raises(RevlError) as caught:
        _env_contract_problem(ir, {"smtp_port": 25}, {},
                              environ={"CLOUD_SMTP_PORT": "25"})
    err = caught.value
    assert err.code == "CONFIG_SOURCE"
    assert "CLOUD_SMTP_PORT" in err.message and "--env FILE" in err.message
    assert err.plain == ("`smtp_port` arrives both from `CLOUD_SMTP_PORT` and "
                         "from the environment file; keep one.")


def test_a_field_with_no_source_still_arrives_through_the_env_file():
    ir = _ir(BOOT)
    assert _boots(ir, {}, {"mode": "real"})["mode"] == "real"


# (4) `Secret[Str] from arg` is a parse refusal

def test_a_secret_from_a_program_flag_is_refused_at_parse_time():
    src = SECRET.replace('from env "CLOUD_SIGNING_KEY"', 'from arg "--signing"')
    with pytest.raises(RevlError) as caught:
        _ir(src)
    err = caught.value
    assert err.code == "G-SECRET"
    assert "`signing`" in err.message
    assert err.plain and "from env" in err.plain


def test_a_source_outside_a_boot_component_is_refused():
    src = """
service Env { fn port() -> Int }
component C provides env: Env {
  config { port: Int = 1 from env "PORT" }
  provide env { fn port() = config.port }
}
"""
    with pytest.raises(RevlError) as caught:
        _ir(src)
    assert caught.value.code == "CONFIG_SOURCE"
    assert caught.value.plain and "`port`" in caught.value.plain


# (5) `REVL_SECRET_<NAME>` seats a `secret ... for` binding, never a config
# field, so it is not a second door into a `Secret` field of the same name.

BOUND_SECRET = """
secret signing for net.send

extern emission[net.send] fn send(m: Str) -> Int = @py { return len(m) + len(signing) }

service Env { fn port() -> Int }

boot component CloudBoot provides env: Env {
  config { signing: Secret[Str], port: Int = 1 }
  provide env { fn port() = config.port }
}
"""


def test_revl_secret_beside_a_secret_field_from_the_env_file_boots():
    ir = _ir(BOUND_SECRET)
    table = _boots(ir, {"REVL_SECRET_SIGNING": "k2"}, env={"signing": "k1"})
    assert table["signing"] == "k1"


def test_revl_secret_beside_a_secret_field_from_its_variable_boots():
    ir = _ir(SECRET)
    table = _boots(ir, {"CLOUD_SIGNING_KEY": "k1", "REVL_SECRET_SIGNING": "k2"})
    assert table["signing"] == "k1"


def test_a_secret_read_from_its_variable_stays_secret():
    ir = _ir(SECRET)
    table = _boots(ir, {"CLOUD_SIGNING_KEY": "k1"})
    assert table["signing"] == "k1"
    row = next(r for r in audit_report(ir)["env"]["fields"] if r["name"] == "signing")
    assert row["secret"] is True


# a malformed `not` or `from` clause carries a code and a plain sentence

@pytest.mark.parametrize("clause, message, plain", [
    ('not "x" = 1', "`not` must be followed by `under` or `in`",
     "`not` on `port` must be followed by `under` or `in`"),
    ('= 1 from disk "PORT"', "expected `env` or `arg` after `from`",
     "`from` on `port` must say where the value comes from"),
    ('= 1 from env ""', "names an empty source",
     "`port` reads its value from a source with an empty name"),
])
def test_a_malformed_clause_is_refused_with_a_plain_sentence(clause, message, plain):
    src = (
        "service Env { fn port() -> Int }\n"
        "boot component CloudBoot provides env: Env {\n"
        f"  config {{ port: Int {clause} }}\n"
        "  provide env { fn port() = config.port }\n"
        "}\n")
    with pytest.raises(RevlError) as caught:
        _ir(src)
    err = caught.value
    assert message in err.message
    assert err.code == "CONFIG_SOURCE"
    assert err.plain and plain in err.plain


# (6) `not under` admits "x" and refuses "revl-sp-admin-1"

def test_not_under_admits_outside_values_and_refuses_the_prefix():
    ir = _ir(BOOT)
    assert _field(ir, "audience")["bound"] == {
        "kind": "under", "prefix": "revl-sp-admin", "negated": True}
    assert _boots(ir, {"CLOUD_AUDIENCE": "x"})["audience"] == "x"
    problem = _env_contract_problem(ir, {}, {},
                                    environ={"CLOUD_AUDIENCE": "revl-sp-admin-1"})
    assert problem is not None
    assert '`not under "revl-sp-admin"`' in problem
    assert "revl-sp-admin-1" not in problem


def test_not_in_refuses_a_listed_value():
    src = BOOT.replace('mode: Str in ["mock", "real"]', 'mode: Str not in ["real"]')
    ir = _ir(src)
    assert _env_contract_problem(ir, {"mode": "mock"}, {}, environ={}) is None
    problem = _env_contract_problem(ir, {"mode": "real"}, {}, environ={})
    assert problem is not None and "`not in" in problem


# (7) `in [1..65535]` admits 587 and refuses 70000

def test_a_range_bound_admits_inside_and_refuses_outside():
    ir = _ir(BOOT)
    assert _field(ir, "smtp_port")["bound"] == {
        "kind": "in", "values": [{"kind": "range", "lo": 1, "hi": 65535}]}
    assert _boots(ir, {"CLOUD_SMTP_PORT": "587"})["smtp_port"] == 587
    problem = _env_contract_problem(ir, {}, {}, environ={"CLOUD_SMTP_PORT": "70000"})
    assert problem is not None and "`in [1..65535]`" in problem


def test_a_range_also_bounds_a_value_from_the_env_file():
    src = BOOT.replace(' from env "CLOUD_SMTP_PORT"', "")
    ir = _ir(src)
    assert _env_contract_problem(ir, {"smtp_port": 587}, {}, environ={}) is None
    assert _env_contract_problem(ir, {"smtp_port": 0}, {}, environ={}) is not None


def test_a_range_over_non_integers_is_refused():
    src = BOOT.replace("[1..65535]", '[1.."x"]')
    with pytest.raises(RevlError) as caught:
        _ir(src)
    assert caught.value.code == "T1" and caught.value.plain


# (8) `revl audit` JSON shows the source, and the crossing carries it

def test_the_audit_shows_the_source_and_never_a_value():
    audit = audit_report(_ir(BOOT))
    rows = {row["name"]: row for row in audit["env"]["fields"]}
    assert rows["smtp_port"]["source"] == {"kind": "env", "name": "CLOUD_SMTP_PORT"}
    assert "source" not in rows["mode"]
    tokens = crossings(audit)
    assert "env:smtp_port:in=1..65535:env=CLOUD_SMTP_PORT" in tokens
    assert "env:audience:not-under=revl-sp-admin:env=CLOUD_AUDIENCE" in tokens
    # a field with no source keeps the earlier three-part spelling
    assert "env:mode:in=mock|real" in tokens


def test_the_audit_cli_json_shows_the_source(tmp_path):
    path = tmp_path / "boot.rvl"
    path.write_text(BOOT, encoding="utf-8")
    out = subprocess.run(
        [sys.executable, "-m", "revl", "audit", str(path), "--json"],
        capture_output=True, text=True, cwd=tmp_path, env=_child_env(), check=True)
    rows = {row["name"]: row for row in json.loads(out.stdout)["env"]["fields"]}
    assert rows["smtp_port"]["source"]["name"] == "CLOUD_SMTP_PORT"


# the end-to-end door: `revl run` reads the variable

def _run(tmp_path, src: str, extra_env: dict) -> subprocess.CompletedProcess:
    path = tmp_path / "boot.rvl"
    path.write_text(src, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", str(path), "--plan"],
        capture_output=True, text=True, cwd=tmp_path, env=_child_env(extra_env))


def test_revl_run_reads_the_declared_variable(tmp_path):
    done = _run(tmp_path, BOOT, {"CLOUD_SMTP_PORT": "2525"})
    assert done.returncode == 0, done.stderr
    assert "'smtp_port': 2525" in done.stdout
    assert "smtp_port <- env:CLOUD_SMTP_PORT" in done.stdout


def test_revl_run_refuses_a_missing_required_variable(tmp_path):
    done = _run(tmp_path, REQUIRED, {})
    assert done.returncode != 0
    assert "CLOUD_SMTP_PORT" in done.stderr and "is not set" in done.stderr


def test_revl_run_boots_a_bound_secret_beside_a_secret_field_from_the_env_file(tmp_path):
    env_file = tmp_path / "boot.env.toml"
    env_file.write_text('signing = "k1"\n', encoding="utf-8")
    path = tmp_path / "boot.rvl"
    path.write_text(BOUND_SECRET, encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "revl", "run", str(path), "--plan",
         "--env", str(env_file)],
        capture_output=True, text=True, cwd=tmp_path,
        env=_child_env({"REVL_SECRET_SIGNING": "k2"}))
    assert done.returncode == 0, done.stderr

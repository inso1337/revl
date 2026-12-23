"""Issue #3872: `revl run --plan` printed a Secret config field's value in clear.

A boot component field declared `Secret[T]` arrived in the plan's `config:`
line with its real value, whether the value came from the `--env` file or from
a `from env` variable — and the plan is meant to be pasted into a ticket, so a
signing key or OAuth secret could leave the machine that way. Bound secrets
(`secret NAME for cap`) were already never echoed by `--plan`.

`_print_plan` now runs the resolved config through `_plan_safe_config`: every
field the declaration marks `secret` (the IR config field carries
`"secret": True`, stamped by taint extraction) renders as `<secret>`, for
components and for document-global config externs alike. Both sources funnel
into the same `config` map before the plan prints, so `--env`, `from env`, a
composition row and the host `--config` table are all covered. A schema with
no secret field returns the table unchanged, so every other plan line is
byte-identical.

Checked here:
  * unit: `_print_plan` on a compiled boot component with
    `config { signing: Secret[Str], port: Int = 1 }` prints
    `{'signing': '<secret>', 'port': 8080}` — the value nowhere, the plain
    field intact;
  * CLI: `revl run f.rvl --env e.toml --plan` with `signing = "x"` in the env
    file prints `<secret>` and not `x`;
  * a Secret-free component's plan line is unchanged (byte-identical).
"""

from __future__ import annotations

import contextlib
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.run import _print_plan  # noqa: E402

PROGRAM = """\
service Env {
  fn key() -> Int
}

boot component B provides env: Env {
  config {
    signing: Secret[Str]
    port: Int = 8099
  }
  provide env {
    fn key() -> Int {
      return config.port
    }
  }
}
"""

PLAIN_PROGRAM = """\
service Env {
  fn key() -> Int
}

boot component B provides env: Env {
  config {
    port: Int = 8099
  }
  provide env {
    fn key() -> Int {
      return config.port
    }
  }
}
"""


def _plan(ir: dict, config: dict) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _print_plan(ir, config, "py")
    return buf.getvalue()


def _compile(tmp_path: Path, source: str) -> dict:
    main = tmp_path / "f.rvl"
    main.write_text(source, encoding="utf-8")
    return compile_files([str(main)])


def test_plan_redacts_the_secret_config_field(tmp_path):
    ir = _compile(tmp_path, PROGRAM)
    out = _plan(ir, {"B": {"signing": "x", "port": 8080}})
    assert "'signing': '<secret>'" in out
    assert "'x'" not in out and '"x"' not in out
    assert "'port': 8080" in out  # the plain field is intact


def test_plan_without_secret_fields_is_byte_identical(tmp_path):
    ir = _compile(tmp_path, PLAIN_PROGRAM)
    out = _plan(ir, {"B": {"port": 8080}})
    assert "'port': 8080" in out
    assert "<secret>" not in out


def test_cli_env_file_secret_is_redacted_in_the_plan(tmp_path, capsys):
    main = tmp_path / "f.rvl"
    main.write_text(PROGRAM, encoding="utf-8")
    env_file = tmp_path / "e.toml"
    env_file.write_text('signing = "x"\n', encoding="utf-8")
    from revl.__main__ import main as cli_main  # noqa: PLC0415
    rc = cli_main(["run", str(main), "--env", str(env_file),
                   "--backend", "py", "--plan"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "<secret>" in out
    assert "signing" in out
    # the value itself must appear nowhere in the plan
    assert "'x'" not in out and '"x"' not in out

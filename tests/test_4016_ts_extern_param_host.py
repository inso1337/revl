"""An extern parameter named like ts scaffolding reads its argument (#4016).

The verbatim `@ts` body of an extern names its parameters itself. The ts
emitter renamed a parameter spelled like an emitter scaffolding name (`host`,
`ctx`, `rawConfig`, `Context`; `config` is a revl keyword) to `host_` and so on, while the body
still read `host`, which is the runtime's imported `host` object. `zz(1, "h")`
returned the runtime object on ts and `"h"` on py. The function holding the
body now declares its parameters by their source spelling, so the parameter
shadows the runtime name inside the body, as on py (#3631) and go/java (#3620).
The wrappers that hold no author text (the `Secret[T]` origin marking, the
computer-use crossing) keep the renamed spelling, since they read the runtime
`host` themselves.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import revl.test as T  # noqa: E402
from _backend_import import backend_emitter  # noqa: E402
from revl import compile_source  # noqa: E402
from revl.compiler import compile_files  # noqa: E402

TS = backend_emitter("typescript")

SOURCE = """\
extern pure fn zz(pid: Int, host: Str) -> Str
  = @py {
return host
  }
  = @ts {
return host
  }
test "the host parameter is the argument" { assert zz(1, "h") == "h" }
"""

_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",") if t.strip()}


def _need(tier: str, reason: str | None) -> None:
    if reason is None:
        return
    if tier in _REQUIRED:
        pytest.fail(f"REVL_REQUIRE_TIERS names {tier}, but {reason}")
    pytest.skip(reason)


def _emitted(source: str) -> str:
    return TS.emit(compile_source(source, "extern_param_4016.rvl"))


@pytest.mark.parametrize("param", ["host", "ctx", "rawConfig", "Context", "host_"])
def test_ts_body_function_declares_the_source_spelling(param):
    source = f"extern pure fn bump({param}: Str) -> Str = @ts {{ return {param} }}\n"
    text = _emitted(source)
    assert f"export function bump({param}: string): string {{" in text


def test_ts_js_reserved_parameter_is_still_renamed():
    text = _emitted("extern pure fn bump(delete: Str) -> Str = @ts { return delete_ }\n")
    assert "export function bump(delete_: string): string {" in text


def test_ts_secret_origin_wrapper_keeps_the_runtime_host():
    source = "extern pure fn mint(host: Str) -> Secret[Str] = @ts { return host }\n"
    text = _emitted(source)
    assert "function _revl_secret_mint(host: string): string {" in text
    assert "export function mint(host_: string): string {" in text
    assert "  return host.secretResult(_revl_secret_mint(host_))" in text


def _ir(tmp_path: Path):
    main = tmp_path / "extern_host_4016.rvl"
    main.write_text(SOURCE, encoding="utf-8")
    return compile_files([str(main)])


def test_py_reads_the_argument(tmp_path):
    verdict, detail = T._RAW_RUNNERS["py"](_ir(tmp_path))
    assert verdict == "pass", detail


def test_ts_reads_the_argument(tmp_path):
    reason = None
    if shutil.which("node") is None:
        reason = "node is not on PATH"
    elif T.vitest_command() is None:
        reason = "vitest is not installed (cd backends/typescript && npm ci)"
    _need("ts", reason)
    verdict, detail = T._RAW_RUNNERS["ts"](_ir(tmp_path))
    assert verdict == "pass", detail

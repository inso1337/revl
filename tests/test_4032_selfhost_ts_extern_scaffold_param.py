"""PR #4032 hold, the selfhost twin of #4016: an extern parameter named like
the ts runtime scaffolding must not shadow the runtime name inside a wrapper.

The reference emitter (fixed by PR #4032, backends/typescript/emit.py's
`_emit_ts_externs`) declares an extern's WRAPPERS through the scaffolding
ladder (`_ident` at the "extern parameter name" role: `host` -> `host_`, and
the user's own `host_` -> `host__`) and the function holding the verbatim
`@ts` body through the SOURCE spelling (`body_params`: the JS keyword ladder
only), so the wrapper reads the runtime `host` and the body reads the
argument. The selfhost emitter (selfhost/emit_ts.rvl's `emit_externs`) used ONE
spelling for both — `ident`, the JS keyword ladder only — so a wrapper
parameter named `host` shadowed the runtime import and `host.secretResult(...)`
was applied to the string argument: a runtime TypeError, a miscompile the
reference tier did not have. The selfhost emitter now mirrors the reference:
wrappers and their argument lists through `mangle_scaffold` (the JS keyword +
EMITTER_RESERVED ladder, selfhost/emit_ts_core.rvl), the body function through
`ident`.

These tests pin that agreement on the input class (byte-for-byte against the
reference, per shape and per parameter name), assert the two spellings on the
selfhost output directly, and run the selfhost-emitted wrapper under node
against a stub runtime whose `host.secretResult` records its receiver, which
proves which `host` the wrapper read. `config` is not in the parameter list:
it is a revl keyword and the frontend refuses it as a parameter name on every
tier.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from revl import compile_files, compile_source  # noqa: E402

_REQUIRED = {t.strip() for t in os.environ.get("REVL_REQUIRE_TIERS", "").split(",") if t.strip()}


def _need(tier: str, reason: str | None) -> None:
    if reason is None:
        return
    if tier in _REQUIRED:
        pytest.fail(f"REVL_REQUIRE_TIERS names {tier}, but {reason}")
    pytest.skip(reason)


def _load_reference_emit():
    spec = importlib.util.spec_from_file_location(
        "tsemit_reference_4032", ROOT / "backends" / "typescript" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_selfhost_emitter() -> dict:
    """Compile selfhost/emit_ts.rvl, emit python, exec it (the same harness
    tests/test_selfhost_emit_ts.py's byte-agreement oracle uses)."""
    ir = compile_files([str(ROOT / "selfhost" / "emit_ts.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "tsemit_selfhost_backend_4032", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_emit_ts_4032.py", "exec"), namespace)
    finally:
        if had_runtime:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def reference():
    return _load_reference_emit()


@pytest.fixture(scope="module")
def selfhost():
    return _exec_selfhost_emitter()


# The parameter names in the input class, with the spelling the verbatim body
# reads (the JS keyword ladder applied to the source spelling: `delete` ->
# `delete_`, `static_` -> `static__`; a scaffolding name is NOT laddered in the
# body, which is the whole point of the fix).
PARAMS = [
    ("host", "host"),
    ("ctx", "ctx"),
    ("rawConfig", "rawConfig"),
    ("Context", "Context"),
    ("host_", "host_"),
    ("delete", "delete_"),
    ("static_", "static__"),
    ("u", "u"),
]

SHAPES = [
    ("plain", "extern pure fn f({p}: Str) -> Str = @ts {{ return {r} }}\n"),
    ("secret", "extern pure fn f({p}: Str) -> Secret[Str] = @ts {{ return {r} }}\n"),
    ("secret_async",
     "extern emission async fn f({p}: Str) -> Secret[Str] = @ts {{ return {r} }}\n"),
]


def _emitBoth(reference, selfhost, ir):
    return reference.emit(ir), selfhost["emit_ts_src"](ir)


@pytest.mark.parametrize("shape,tmpl", SHAPES, ids=[s[0] for s in SHAPES])
@pytest.mark.parametrize("param,read", PARAMS, ids=[p[0] for p in PARAMS])
def test_selfhost_matches_reference_byte_for_byte(reference, selfhost, shape, tmpl, param, read):
    """The selfhost emitter's output == the reference's, byte-for-byte, for an
    extern whose parameter is named like the runtime scaffolding, in every
    wrapper shape. On the unmodified head the wrapper shapes diverge for the
    scaffolding-family names (the selfhost wrapper declared the source
    spelling and shadowed the runtime import)."""
    ir = compile_source(tmpl.format(p=param, r=read), "extern_scaffold_4032.rvl")
    want, got = _emitBoth(reference, selfhost, ir)
    assert got == want, (
        f"selfhost ts emitter diverged from the reference on shape={shape} "
        f"param={param}\n--- reference ---\n{want}\n--- selfhost ---\n{got}"
    )


@pytest.mark.parametrize("param,read", PARAMS, ids=[p[0] for p in PARAMS])
def test_selfhost_ref_thunk_matches_reference(reference, selfhost, tmp_path, param, read):
    """The `@ts ref` lazy-import thunk is a wrapper too (it reads the runtime
    `host` for a declared `Secret[T]` return), so it takes the scaffolding
    spelling as well."""
    source = tmp_path / "ref_extern_4032.rvl"
    source.write_text(
        f'extern pure fn f({param}: Str) -> Secret[Str] '
        f'= @ts ref mintToken from "./ref_host.ts"\n', encoding="utf-8")
    (tmp_path / "ref_host.ts").write_text(
        "export function mintToken(s) { return s }\n", encoding="utf-8")
    ir = compile_files([str(source)])
    want, got = _emitBoth(reference, selfhost, ir)
    assert got == want, (
        f"selfhost ts emitter diverged from the reference on the ref thunk "
        f"with param={param}\n--- reference ---\n{want}\n--- selfhost ---\n{got}"
    )


def test_secret_wrapper_declares_the_scaffolding_spelling(selfhost):
    """The exported `Secret[T]` wrapper declares `host_` (the scaffolding
    ladder) and reads the runtime `host`; the inner body function declares the
    source spelling `host`, so the verbatim body reads the argument. On the
    unmodified head the wrapper declared `host` and shadowed the import."""
    ir = compile_source(
        "extern pure fn mint(host: Str) -> Secret[Str] = @ts { return host }\n",
        "extern_scaffold_4032.rvl")
    text = selfhost["emit_ts_src"](ir)
    assert "export function mint(host_: string): string {" in text
    assert "  return host.secretResult(_revl_secret_mint(host_))" in text
    assert "function _revl_secret_mint(host: string): string {" in text


def test_ladder_stays_injective_at_the_user_rung(selfhost):
    """A parameter the user spelled `host_` laddders to `host__` on the wrapper
    and keeps `host_` on the body function, so the two spellings never
    collide."""
    ir = compile_source(
        "extern pure fn mint(host_: Str) -> Secret[Str] = @ts { return host_ }\n",
        "extern_scaffold_4032.rvl")
    text = selfhost["emit_ts_src"](ir)
    assert "export function mint(host__: string): string {" in text
    assert "  return host.secretResult(_revl_secret_mint(host__))" in text
    assert "function _revl_secret_mint(host_: string): string {" in text


def test_js_keyword_ladder_is_unchanged_on_both_spellings(selfhost):
    """Control: a JS reserved word ladders identically on the wrapper and the
    body (`delete` -> `delete_`), before and after the fix — the fix added the
    scaffolding family to the wrapper spelling only."""
    ir = compile_source(
        "extern pure fn mint(delete: Str) -> Secret[Str] = @ts { return delete_ }\n",
        "extern_scaffold_4032.rvl")
    text = selfhost["emit_ts_src"](ir)
    assert "export function mint(delete_: string): string {" in text
    assert "  return host.secretResult(_revl_secret_mint(delete_))" in text
    assert "function _revl_secret_mint(delete_: string): string {" in text


_STUB_RUNTIME = """\
export const host = {
  secretResult(value) {
    return { marked: value };
  },
};
"""

_DRIVER = """\
import { mint } from "./mod.ts";
try {
  const v = mint("h");
  console.log("RESULT:", JSON.stringify(v));
} catch (e) {
  console.log("THREW:", e.constructor.name + ": " + e.message);
}
"""


def test_selfhost_emitted_wrapper_runs_under_node(selfhost):
    """Run the selfhost-emitted module under node against a stub runtime whose
    `host.secretResult` marks its argument. The wrapper must read the RUNTIME
    `host` (the stub) and the body must read the ARGUMENT, so `mint("h")`
    returns `{marked: "h"}`. On the unmodified head the wrapper's own parameter
    shadowed the import and the call threw `TypeError: host.secretResult is not
    a function` — the proven miscompile. The stub stands in for
    backends/typescript/runtime.ts's `host.secretResult` (same contract: mark
    and return), so the run needs no npm install; the emitted module's
    `import type { Context } from 'cordis'` is erased by node's type stripping.
    """
    node = shutil.which("node")
    _need("ts", None if node is not None else "node is not on PATH")
    ir = compile_source(
        "extern pure fn mint(host: Str) -> Secret[Str] = @ts { return host }\n",
        "extern_scaffold_4032.rvl")
    text = selfhost["emit_ts_src"](ir)
    with tempfile.TemporaryDirectory(prefix="revl-4032-node-") as td:
        d = Path(td)
        (d / "sub").mkdir()
        # the emitted header imports `host` from '../runtime.ts'
        (d / "runtime.ts").write_text(_STUB_RUNTIME, encoding="utf-8")
        (d / "sub" / "mod.ts").write_text(text, encoding="utf-8")
        (d / "sub" / "driver.ts").write_text(_DRIVER, encoding="utf-8")
        result = subprocess.run([node, str(d / "sub" / "driver.ts")],
                                capture_output=True, text=True)
    out = (result.stdout + result.stderr).strip()
    assert 'RESULT: {"marked":"h"}' in out, (
        f"the selfhost-emitted wrapper did not read the runtime host and the "
        f"argument under node:\n{out}"
    )

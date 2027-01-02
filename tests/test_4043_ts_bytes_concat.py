"""Issue #4043: `Bytes.concat` throws on the ts tier.

`concat` is shared by Str, List and Bytes, and the builtin node carries no
receiver type, so the ts emitter routes it through `revlConcat` — a helper
that dispatches on the receiver at run time, the same pattern `slice`,
`length` and `indexOf` already use. A Bytes receiver is a Uint8Array, which
has no `.concat`: the bare lowering parsed fine and threw
`TypeError: ... concat is not a function` at run time, while the reference
and self-host emitters agreed with each other on the broken bytes.

Checked here:
  * emit text: all three call sites (Str, List, Bytes) route through
    `revlConcat` and the overloaded helper is emitted (reference emitter);
  * byte agreement: the reference and self-host emitters produce identical
    bytes on the corpus document;
  * node runs the emitted module on both sides and all three receiver
    families answer correctly — on the base emitter node throws
    `TypeError: a.concat is not a function` at the Bytes call.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_files  # noqa: E402

CORPUS_DOC = ROOT / "tests" / "fixtures" / "emit_ts_corpus" / "bytes_concat.rvl"

DRIVER = (
    '\nconsole.log(joinText("ab", "cd"));'
    '\nconsole.log(String(joinList([1n, 2n], [3n]).length));'
    '\nconst r = joinBytes(new Uint8Array([1, 2]), new Uint8Array([3, 4]));'
    '\nconsole.log(String(r.length) + ":" + String(r[0]) + String(r[3]));\n'
)


def _load_reference_emit():
    spec = importlib.util.spec_from_file_location(
        "tsemit_reference_4043", ROOT / "backends" / "typescript" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_selfhost_emitter() -> dict:
    """Compile selfhost/emit_ts.rvl, emit python, exec it — the same loading
    tests/test_selfhost_emit_ts.py uses, so the port under test is the file
    this change edits (selfhost/emit_ts_core.rvl rides in its import closure).
    """
    ir = compile_files([str(ROOT / "selfhost" / "emit_ts.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "pyemit_4043", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(module.emit(ir), "selfhost_emit_ts.py", "exec"), namespace)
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


def test_concat_routes_through_the_dispatched_helper(reference):
    ir = compile_files([str(CORPUS_DOC)])
    out = reference.emit(ir)
    # the helper is emitted ...
    assert "function revlConcat" in out
    # ... and all three receiver families route through it
    for fn in ("joinText", "joinList", "joinBytes"):
        body = out.split(f"export function {fn}", 1)[1].split("export function", 1)[0]
        assert "revlConcat(" in body, f"{fn} does not route through revlConcat"
    # the Str and List calls keep their previous behaviour inside the helper
    assert 'if (typeof a === "string") return a + (b as string)' in out
    assert "return (a as unknown[]).concat(b as unknown[])" in out


def test_corpus_document_is_byte_identical_across_emitters(reference, selfhost):
    ir = compile_files([str(CORPUS_DOC)])
    want = reference.emit(ir)
    got = selfhost["emit_ts_src"](ir)
    assert got == want
    assert "function revlConcat" in want


@pytest.mark.parametrize("side", ["reference", "selfhost"])
def test_node_runs_the_emitted_module(reference, selfhost, tmp_path, side):
    """The established runtime pattern from tests/test_selfhost_emit_ts.py: a
    stub `runtime.ts` beside a `pkg/` holding the module, so the emitted
    `../runtime.ts` import resolves, then plain `node` (22.18+ strips types).
    Str and List keep their previous answers; Bytes now concatenates instead
    of throwing."""
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    ir = compile_files([str(CORPUS_DOC)])
    src = reference.emit(ir) if side == "reference" else selfhost["emit_ts_src"](ir)
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(src + DRIVER, encoding="utf-8")
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True,
                          timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["abcd", "3", "4:14"]

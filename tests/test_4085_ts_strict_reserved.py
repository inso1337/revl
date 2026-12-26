"""Issue #4085: the six words reserved in strict-mode code — `implements`,
`interface`, `package`, `private`, `protected`, `public` — are legal revl
identifiers, and every ES module is strict-mode code, so the ts emitter must
escape them one rung (`public` -> `public_`) at a parameter or local binding
and at every read. Before this fix both ts emitters wrote the word bare, agreed
with each other, and node refused the emitted module with
ERR_INVALID_TYPESCRIPT_SYNTAX.

Checked here:
  * emit text: each of the six words, as a parameter and as a local, comes out
    escaped at the binding and at every read, with no bare occurrence left
    (reference emitter);
  * byte agreement: the reference and the self-host emitter produce identical
    bytes on the corpus document;
  * node runs the emitted module (reference and self-host sides) and the
    exported functions answer correctly — on the base emitter node refuses the
    module at the bare `public` parameter.
"""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.compiler import compile_files  # noqa: E402

STRICT_WORDS = ["implements", "interface", "package", "private", "protected", "public"]
CORPUS_DOC = ROOT / "tests" / "fixtures" / "emit_ts_corpus" / "strict_reserved_bindings.rvl"

DOC_TEMPLATE = """\
fn flagged({word}: Bool, name: Str) -> Str {{
  if ({word}) {{
    return name
  }}
  return "x"
}}

fn counted(x: Int) -> Int {{
  let {word} = x + 1
  return {word} * 2
}}
"""


def _load_reference_emit():
    spec = importlib.util.spec_from_file_location(
        "tsemit_reference_4085", ROOT / "backends" / "typescript" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_selfhost_emitter() -> dict:
    """Compile selfhost/emit_ts.rvl, emit python, exec it — the same loading
    tests/test_selfhost_emit_ts.py uses, so the port under test is the file this
    change edits (selfhost/emit_ts_core.rvl rides along in its import closure).
    """
    ir = compile_files([str(ROOT / "selfhost" / "emit_ts.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "pyemit_4085", ROOT / "backends" / "python" / "emit.py")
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


def _compile_doc(tmp_path: Path, src: str) -> dict:
    doc = tmp_path / "doc.rvl"
    doc.write_text(src, encoding="utf-8")
    return compile_files([str(doc)])


@pytest.mark.parametrize("word", STRICT_WORDS)
def test_each_strict_word_escapes_at_parameter_and_local(reference, tmp_path, word):
    ir = _compile_doc(tmp_path, DOC_TEMPLATE.format(word=word))
    out = reference.emit(ir)
    # the binding and every read carry the escaped spelling ...
    assert f"{word}_" in out
    # ... and no bare occurrence of the word survives anywhere in the module
    assert not re.search(rf"\b{word}\b", out), out


def test_corpus_document_is_byte_identical_across_emitters(reference, selfhost):
    ir = compile_files([str(CORPUS_DOC)])
    want = reference.emit(ir)
    got = selfhost["emit_ts_src"](ir)
    assert got == want
    assert "public_" in want


@pytest.mark.parametrize("side", ["reference", "selfhost"])
def test_node_runs_the_emitted_module(reference, selfhost, tmp_path, side):
    """The established runtime pattern from tests/test_selfhost_emit_ts.py: a
    stub `runtime.ts` beside a `pkg/` holding the module, so the emitted
    `../runtime.ts` import resolves, then plain `node` (22.18+ strips types)."""
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    ir = compile_files([str(CORPUS_DOC)])
    src = reference.emit(ir) if side == "reference" else selfhost["emit_ts_src"](ir)
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(
        src
        + "\nconsole.log(String(strictParams(true, true, true, true, true, true)));"
        + "\nconsole.log(String(strictLocals(21n)));\n",
        encoding="utf-8")
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True,
                          timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["1", "46"]

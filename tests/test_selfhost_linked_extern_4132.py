"""Issue #4132: arithmetic on a used module's extern result keeps the Int
overflow check in the self-host compiler.

The reference lowers the MERGED program, so a body that does arithmetic on a
linked extern's result is typed by that extern's signature and the bin node
carries the `operands` annotation the emitters read for the check. The native
driver lowered the document alone and linked the externs into the IR
afterwards, so the annotation — and the check — was missing: the py tier
emitted the generic `_revl_add` helper, the ts tier no `revlI64` wrap, the
rust tier a bare `+`. The driver now threads the pure closure's module texts
into the producer (`lower_to_ir_linked_refs_at`), whose callable table feeds
the fn bodies and — like the reference's `_lower_tests` (roadmap item 182),
which gives a test body the same callable scope a fn body has — the test
bodies.

Every document below is compiled both ways and the target bytes compared: the
reference `compile_files` over the file set, emitted by the reference emitter,
against the native `compile_to_at`, per tier. The root-module documents are
the issue's "unaffected" controls; the root `test_body` one also pins the
test-scope half of the fix, which the root-module fn bodies already had.
"""

import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402

TIER_SUBDIR = {"py": "python", "rust": "rust", "ts": "typescript"}


def _exec_selfhost(rvl_relpath: str) -> dict:
    """Compile a self-host stage with revl, emit python, exec it, and return
    its module namespace — the same harness tests/test_selfhost_compile.py
    uses."""
    ir = compile_files([str(ROOT / rvl_relpath)])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "pyemit_" + rvl_relpath.replace("/", "_") + "_4132",
        ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir),
                     rvl_relpath.replace("/", "_") + "_4132.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


def _load_reference_emit(tier: str):
    """The reference emitter for a tier, loaded by path — the exact file the
    self-host emitter mirrors, and the ground truth for ``compile to <tier>``."""
    spec = importlib.util.spec_from_file_location(
        "ref_emit_" + tier + "_4132", ROOT / "backends" / TIER_SUBDIR[tier] / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.emit


@pytest.fixture(scope="module")
def compile_rvl() -> dict:
    """selfhost/compile.rvl — the co-compiled native pipeline. The path-taking
    driver is handed the same CWD-relative spelling the reference's
    ``parse_file`` stamps, so the byte comparison names the same file."""
    ns = _exec_selfhost("selfhost/compile.rvl")
    native_at = ns["compile_to_at"]
    ns["compile_to_at"] = lambda s, t, p: native_at(s, t, os.path.relpath(p) if p else p)
    return ns


@pytest.fixture(scope="module")
def reference_emit() -> dict:
    return {tier: _load_reference_emit(tier) for tier in TIER_SUBDIR}


LIB = ("pub extern pure fn opener(s: Str) -> Int "
       "= @py { return len(s) } = @rs { s.len() as i64 } = @ts { return s.length }\n")

ROOT_EXTERN = ("extern pure fn opener(s: Str) -> Int "
               "= @py { return len(s) } = @rs { s.len() as i64 } = @ts { return s.length }\n")

# The issue's affected shapes, plus its unaffected controls (a plain call and
# a same-width equality carry no annotation either way) and a test body, which
# the reference types in the same callable scope as a fn body.
SHAPES = {
    "add_right": 'fn f(s: Str) -> Int {\n  return opener(s) + 1\n}\n',
    "add_left": 'fn f(s: Str) -> Int {\n  return 1 + opener(s)\n}\n',
    "mul": 'fn f(s: Str) -> Int {\n  return opener(s) * 2\n}\n',
    "let_bind": 'fn f(s: Str) -> Int {\n  let n = opener(s)\n  return n + 1\n}\n',
    "plain_call": 'fn f(s: Str) -> Int {\n  return opener(s)\n}\n',
    "equality": 'fn f(s: Str) -> Bool {\n  return opener(s) == 1\n}\n',
    "test_body": ('fn f(s: Str) -> Int {\n  return opener(s)\n}\n'
                  'test "t" {\n  assert opener("x") + 1 == 2\n}\n'),
}


@pytest.mark.parametrize("tier", ("py", "ts", "rust"))
@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_linked_extern_arithmetic_matches_the_reference(
        compile_rvl, reference_emit, tmp_path, tier, shape):
    """A used module's extern result, arithmeticked on, emits byte-identical
    to the reference on every tier the issue names."""
    (tmp_path / "lib.rvl").write_text(LIB, encoding="utf-8")
    doc = tmp_path / "main.rvl"
    doc.write_text('use "./lib.rvl" { opener }\n' + SHAPES[shape], encoding="utf-8")
    want = reference_emit[tier](compile_files([str(doc)]))
    got = compile_rvl["compile_to_at"](doc.read_text(encoding="utf-8"), tier, str(doc))
    assert got == want


@pytest.mark.parametrize("tier", ("py", "ts", "rust"))
@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_root_extern_arithmetic_control(
        compile_rvl, reference_emit, tmp_path, tier, shape):
    """The same extern declared in the root module — the issue's unaffected
    case for fn bodies; the test_body shape pins the test-scope half of the
    fix (roadmap item 182), which the fn bodies already had."""
    doc = tmp_path / "root.rvl"
    doc.write_text(ROOT_EXTERN + SHAPES[shape], encoding="utf-8")
    want = reference_emit[tier](compile_files([str(doc)]))
    got = compile_rvl["compile_to_at"](doc.read_text(encoding="utf-8"), tier, str(doc))
    assert got == want


def test_producer_threads_the_linked_signature(compile_rvl):
    """The mechanism itself: the wired producer stamps the `operands`
    annotation a linked extern's signature types, and an empty wire is
    byte-identical to the wire-less entry."""
    src = 'use "./lib.rvl" { opener }\n' + SHAPES["add_right"]
    wired = compile_rvl["lower_to_ir_linked_refs_at"](src, "<string>", [], [LIB])
    assert '"operands":"Int"' in wired
    plain = compile_rvl["lower_to_ir_refs_at"](src, "<string>", [])
    assert '"operands":"Int"' not in plain
    assert compile_rvl["lower_to_ir_linked_refs_at"](src, "<string>", [], []) == plain

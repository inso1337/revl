"""Issue #4211: `json_stringify` of a `Map` returned `{}` on the ts tier.

A revl `Map` is a JS `Map` on this tier, and `JSON.stringify` has no case for
one — it wrote `{}` and raised nothing, so every entry was silently lost while
the py tier (a dict) wrote the object. The `@ts` body of `json_stringify`
(stdlib/json.rvl) now converts a Map to a plain object inside its replacer
(`Object.fromEntries`), so stringify walks the entries and every other rule
the replacer already enforces — bigint sentinels, undefined -> null, the
non-finite refusal — keeps applying to the members, exactly as it does for a
record. Keys are `Str`, so the conversion is exact and keeps insertion order,
matching the py dict.

Checked here:
  * emit text: the reference emitter's output carries the Map conversion;
  * byte agreement: the reference and self-host emitters produce identical
    bytes on a document that stringifies Maps (both splice the `@ts` body
    from the same IR, so the stdlib edit reaches them identically);
  * node runs the emitted module on both sides and all six shapes answer
    with the py tier's exact bytes — on the base stdlib node printed `{}`
    for every Map shape;
  * the py tier answers the same six shapes with the same bytes (the
    cross-tier half of the proof, executed here without vitest).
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

from revl.compiler import compile_source  # noqa: E402

STDLIB = (ROOT / "stdlib" / "json.rvl").read_text(encoding="utf-8")

DOC = '''use "stdlib/json.rvl" { json_stringify }

fn show() -> Str {
  let m: Map[Str, Int] = Map.empty().set("a", 1)
  return json_stringify(m)
}
fn showTwo() -> Str {
  let m: Map[Str, Int] = Map.empty()
  return json_stringify(m.set("b", 2).set("a", 1))
}
fn showNested() -> Str {
  let i: Map[Str, Int] = Map.empty()
  let o: Map[Str, Map[Str, Int]] = Map.empty()
  return json_stringify(o.set("a", i.set("b", 2)))
}
fn showList() -> Str {
  let m: Map[Str, Int] = Map.empty()
  let xs: List[Map[Str, Int]] = [m.set("a", 1)]
  return json_stringify(xs)
}
fn showBig() -> Str {
  let m: Map[Str, Int] = Map.empty()
  return json_stringify(m.set("n", 9007199254740993))
}
fn showOpt() -> Str {
  let m: Map[Str, Opt[Str]] = Map.empty()
  return json_stringify(m.set("a", None).set("c", Some("y")))
}
'''

#: the one canonical byte string per shape, identical on py and ts
EXPECTED = [
    '{"a":1}',
    '{"b":2,"a":1}',
    '{"a":{"b":2}}',
    '[{"a":1}]',
    '{"n":9007199254740993}',
    '{"a":null,"c":"y"}',
]

DRIVER = (
    "\nfor (const f of [show, showTwo, showNested, showList, showBig, showOpt])"
    " console.log(f());\n"
)


def _ir() -> dict:
    return compile_source(DOC, "json_map_probe.rvl",
                          modules={"stdlib/json.rvl": STDLIB})


def _load_reference_emit():
    spec = importlib.util.spec_from_file_location(
        "tsemit_reference_4211", ROOT / "backends" / "typescript" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_selfhost_emitter() -> dict:
    """Compile selfhost/emit_ts.rvl, emit python, exec it — the same loading
    tests/test_selfhost_emit_ts.py uses, so the port under test is the file
    whose output must stay byte-identical to the reference."""
    from revl.compiler import compile_files
    ir = compile_files([str(ROOT / "selfhost" / "emit_ts.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "pyemit_4211", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had_runtime = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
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


def test_ts_body_converts_the_map(reference):
    src = reference.emit(_ir())
    assert "x instanceof Map" in src
    assert "Object.fromEntries(x)" in src


def test_emitters_agree_byte_for_byte(reference, selfhost):
    ir = _ir()
    want = reference.emit(ir)
    got = selfhost["emit_ts_src"](ir)
    assert got == want


@pytest.mark.parametrize("side", ["reference", "selfhost"])
def test_node_runs_the_emitted_module(reference, selfhost, tmp_path, side):
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    ir = _ir()
    src = reference.emit(ir) if side == "reference" else selfhost["emit_ts_src"](ir)
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(src + DRIVER, encoding="utf-8")
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines() == EXPECTED


def test_py_tier_answers_the_same_bytes(tmp_path):
    """The py half of the cross-tier proof, executed here: the same six
    shapes stringified on py must equal the strings node printed on ts."""
    spec = importlib.util.spec_from_file_location(
        "pyemit_4211_probe", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ir = _ir()
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "emitted.py", "exec"), namespace)
    finally:
        del sys.modules["runtime"]
    got = [namespace[f]() for f in
           ("show", "showTwo", "showNested", "showList", "showBig", "showOpt")]
    assert got == EXPECTED

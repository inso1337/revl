"""The self-hosted canonical-ABI component target (selfhost/emit_wasm_canonical.rvl):
compiled by revl, emitted through the python backend, executed, and checked
byte-for-byte against the reference (backends/wasm/canonical.py's
``emit_component``) on the wasm canonical corpus.

What is compared, per corpus document:
  * the WIT document (``["wit"]``);
  * the assembled core module (``["core_wat"]``), both before the core
    emitter's reachability sweep and after it. The core module itself is an
    INPUT of this target: canonical.py gets it from the core emitter
    (``emit(..., prune=False)``), and so does this test; the sweep
    (``prune_unreachable_funcs``) is the core emitter's, applied to both sides;
  * the presented function names, the interface and the world.

Refusals: every EmitError the reference raises on this path is a value on the
revl side (``<<REFUSED canonical: <message>>>``) carrying the same message.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, compile_source  # noqa: E402

GOLDEN = ROOT / "backends" / "wasm" / "golden"
CORPUS_DIR = ROOT / "tests" / "fixtures" / "emit_wasm_canonical_corpus"
CORPUS = [
    (GOLDEN / "canonical_echoer.revl", "Echoer"),
    (GOLDEN / "canonical_aggregates.revl", "Registry"),
    (GOLDEN / "canonical_service.revl", "Registry"),
    (CORPUS_DIR / "shapes.rvl", "Shapes"),
]
IDS = [f"{p.stem}:{s}" for p, s in CORPUS]
PACKAGE = "revl:exported"
REFUSED = "<<REFUSED canonical: "


def _reference():
    spec = importlib.util.spec_from_file_location(
        "revl_wasm_canonical_oracle", ROOT / "backends" / "wasm" / "canonical.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_emitted() -> dict:
    ir = compile_files([str(ROOT / "selfhost" / "emit_wasm_canonical.rvl")])
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "wasmcanon_selfhost_backend", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_emit_wasm_canonical.py", "exec"),
             namespace)
    finally:
        if previous is not None:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def emitted():
    return _exec_emitted()


@pytest.fixture(scope="module")
def reference():
    return _reference()


def _core_input(reference, ir, module_name):
    """The unpruned core module canonical.py splices into, from the core
    emitter, exactly as `_core_with_canonical` / `_service_core_with_canonical`
    request it."""
    if module_name == "functions":
        doc = {"ir_version": 3, "types": ir.get("types") or {},
               "functions": ir.get("functions") or [],
               "externs": ir.get("externs") or [], "tests": []}
        return reference._emit_core(doc, prune=False)["functions"]
    return reference._emit_core(ir, prune=False)[module_name]


def _unswept(reference, monkeypatch, ir, service):
    with monkeypatch.context() as m:
        m.setattr(reference._emit_mod, "prune_unreachable_funcs", lambda wat: wat)
        return reference.emit_component(ir, service=service)


def _refusal(text):
    assert text.startswith(REFUSED) and text.endswith(">>"), text[:200]
    return text[len(REFUSED):-2]


@pytest.mark.parametrize("path,service", CORPUS, ids=IDS)
def test_wit_is_byte_identical(emitted, reference, path, service):
    ir = compile_files([str(path)])
    want = reference.emit_component(ir, service=service)["wit"]
    core = _core_input(reference, ir, emitted["canonical_core_module"](ir, service))
    assert emitted["canonical_wit"](ir, service, PACKAGE, core) == want


@pytest.mark.parametrize("path,service", CORPUS, ids=IDS)
def test_core_is_byte_identical_before_the_sweep(emitted, reference, monkeypatch,
                                                 path, service):
    ir = compile_files([str(path)])
    want = _unswept(reference, monkeypatch, ir, service)["core_wat"]
    module_name = emitted["canonical_core_module"](ir, service)
    core = _core_input(reference, ir, module_name)
    got = emitted["canonical_core"](ir, service, PACKAGE, core)
    assert got == want, f"lengths ref={len(want)} got={len(got)}"


@pytest.mark.parametrize("path,service", CORPUS, ids=IDS)
def test_core_is_byte_identical_after_the_sweep(emitted, reference, path, service):
    ir = compile_files([str(path)])
    want = reference.emit_component(ir, service=service)
    module_name = emitted["canonical_core_module"](ir, service)
    core = _core_input(reference, ir, module_name)
    got = reference._emit_mod.prune_unreachable_funcs(
        emitted["canonical_core"](ir, service, PACKAGE, core))
    assert got == want["core_wat"]
    assert list(emitted["canonical_functions"](ir, service)) == want["functions"]
    assert emitted["canonical_interface"](service) == want["interface"]
    assert emitted["canonical_world"](service) == want["world"]


def test_a_custom_package_reaches_wit_and_exports(emitted, reference):
    ir = compile_files([str(GOLDEN / "canonical_aggregates.revl")])
    want = reference.emit_component(ir, service="Registry", package="acme:kit")
    core = _core_input(reference, ir, "functions")
    got = emitted["canonical_core"](ir, "Registry", "acme:kit", core)
    assert reference._emit_mod.prune_unreachable_funcs(got) == want["core_wat"]
    assert emitted["canonical_wit"](ir, "Registry", "acme:kit", core) == want["wit"]


def test_an_arena_unsafe_core_keeps_the_heap(emitted, reference, monkeypatch):
    """item 432(e): a mutable i32 global assigned a computed value refuses the
    per-call arena on both sides, decided from the core text."""
    ir = compile_files([str(GOLDEN / "canonical_aggregates.revl")])
    core = _core_input(reference, ir, "functions")
    marker = "(global $__hp (mut i32)"
    assert marker in core
    unsafe = core.replace(
        marker,
        "(global $kept (mut i32) (i32.const 0))\n"
        "  (func $park (global.set $kept (call $alloc (i32.const 8))))\n  " + marker, 1)
    with monkeypatch.context() as m:
        m.setattr(reference._emit_mod, "prune_unreachable_funcs", lambda wat: wat)
        m.setattr(reference, "_emit_core", lambda doc, prune=True: {"functions": unsafe})
        want = reference.emit_component(ir, service="Registry")["core_wat"]
    got = emitted["canonical_core"](ir, "Registry", PACKAGE, unsafe)
    assert "$__canon_arena_base" not in want
    assert got == want


def _raises(reference, fn):
    with pytest.raises(reference.EmitError) as info:
        fn()
    return str(info.value)


def test_no_lowerable_function_is_refused_by_name(emitted, reference):
    ir = compile_source("fn half(x: Float) -> Float { return x / 2.0 }\n")
    want = _raises(reference, lambda: reference.emit_component(ir, service="Half"))
    assert _refusal(emitted["canonical_wit"](ir, "Half", PACKAGE, "")) == want
    assert _refusal(emitted["canonical_core"](ir, "Half", PACKAGE, "")) == want


def test_a_service_with_no_lowerable_method_is_refused_by_name(emitted, reference):
    ir = compile_source(
        "service Calc {\n  fn half(x: Float) -> Float\n}\n"
        "component Box provides c: Calc {\n  provide c {\n"
        "    fn half(x) = x / 2.0\n  }\n}\n")
    want = _raises(reference, lambda: reference.emit_component(ir, service="Calc"))
    assert "presents no canonical-ABI-emittable method" in want
    assert _refusal(emitted["canonical_wit"](ir, "Calc", PACKAGE, "")) == want


def test_too_many_flat_params_is_refused_by_name(emitted, reference):
    params = ", ".join(f"p{i}: Int" for i in range(17))
    ir = compile_source(f"fn wide({params}) -> Int {{ return p0 }}\n")
    want = _raises(reference, lambda: reference.emit_component(ir, service="Wide"))
    core = _core_input(reference, ir, "functions")
    assert _refusal(emitted["canonical_core"](ir, "Wide", PACKAGE, core)) == want
    assert _refusal(emitted["canonical_wit"](ir, "Wide", PACKAGE, core)) == want


def test_a_method_provided_under_two_keys_is_refused_by_name(emitted, reference):
    ir = compile_source(
        "service Calc {\n  fn dbl(n: Int) -> Int\n}\n"
        "component Box provides a: Calc, b: Calc {\n"
        "  provide a {\n    fn dbl(n) = n + n\n  }\n"
        "  provide b {\n    fn dbl(n) = n * 2\n  }\n}\n")
    want = _raises(reference, lambda: reference.emit_component(ir, service="Calc"))
    assert "provided under more than one key" in want
    core = _core_input(reference, ir, emitted["canonical_core_module"](ir, "Calc"))
    assert _refusal(emitted["canonical_core"](ir, "Calc", PACKAGE, core)) == want
    assert _refusal(emitted["canonical_wit"](ir, "Calc", PACKAGE, core)) == want


def test_a_core_without_a_heap_global_is_refused_by_name(emitted, reference,
                                                         monkeypatch):
    ir = compile_files([str(GOLDEN / "canonical_echoer.revl")])
    bare = "(module\n  (memory (export \"memory\") 1)\n)\n"
    with monkeypatch.context() as m:
        m.setattr(reference, "_emit_core", lambda doc, prune=True: {"functions": bare})
        want = _raises(reference, lambda: reference.emit_component(ir, service="Echoer"))
    assert _refusal(emitted["canonical_core"](ir, "Echoer", PACKAGE, bare)) == want
    assert _refusal(emitted["canonical_wit"](ir, "Echoer", PACKAGE, bare)) == want


def _with_global_write(core, write):
    marker = "(global $__hp (mut i32)"
    return core.replace(
        marker,
        "(global $kept (mut i32) (i32.const 0))\n"
        f"  (func $park {write})\n  " + marker, 1)


@pytest.mark.parametrize("write", [
    "(global.set $kept\u00a0(local.get 0))",          # NBSP: Python's \s
    "(global.set $kept (i32.const\u00e91))",          # e-acute: Python's \b
], ids=["nbsp-after-name", "word-char-after-const"])
def test_a_non_ascii_scan_position_is_refused_by_name(emitted, reference, write):
    """The reference reads these with Unicode classes (each makes the arena
    unsafe); the port reads ASCII, so it refuses by name instead of guessing."""
    ir = compile_files([str(GOLDEN / "canonical_aggregates.revl")])
    core = _with_global_write(_core_input(reference, ir, "functions"), write)
    assert reference._arena_safe(core)[0] is False
    got = _refusal(emitted["canonical_core"](ir, "Registry", PACKAGE, core))
    assert got.startswith("unported: a non-ASCII character")
    assert _refusal(emitted["canonical_wit"](ir, "Registry", PACKAGE, core)) == got


@pytest.mark.parametrize("decl,write", [
    ("(global $kept (mut i32) (i32.const 0))",
     "(global.set $kept \x1c(i32.const 1))"),        # 0x1c after the name: const
    ("(global $kept\x1f (mut i32) (i32.const 0))",
     "(global.set $kept\x1f (local.get 0))"),          # 0x1f ends the name
    ("(global $kept (mut i32) (i32.const 0))",
     "(global.set $kept\x0b(i32.const 1))"),          # VT before the const
], ids=["x1c-before-const", "x1f-ends-name", "vt-before-const"])
def test_python_ascii_whitespace_classes_match(emitted, reference, monkeypatch,
                                               decl, write):
    """Python's `\\s` on str also matches 0x1c..0x1f; the scans read the same
    ASCII set, so the arena verdict and the core text agree byte for byte."""
    ir = compile_files([str(GOLDEN / "canonical_aggregates.revl")])
    marker = "(global $__hp (mut i32)"
    core = _core_input(reference, ir, "functions").replace(
        marker, f"{decl}\n  (func $park {write})\n  " + marker, 1)
    with monkeypatch.context() as m:
        m.setattr(reference._emit_mod, "prune_unreachable_funcs", lambda wat: wat)
        m.setattr(reference, "_emit_core", lambda doc, prune=True: {"functions": core})
        want = reference.emit_component(ir, service="Registry")["core_wat"]
    assert emitted["canonical_core"](ir, "Registry", PACKAGE, core) == want


def test_direct_result_reads_through_a_wrapped_record_or_enum(emitted, reference,
                                                              monkeypatch):
    """Issue #4074: a single-field record wrapping a record or an enum returns
    the value at the bottom (the scalar, the tag), not the inner cell's
    pointer, at any depth. Both sides agree byte for byte."""
    ir = compile_source(
        "type Color = Red | Green | Blue\ntype WI = { n: Int }\n"
        "type WB = { b: Bool }\ntype WWB = { w: WB }\n"
        "type WW = { w: WI }\ntype WC = { c: Color }\n"
        "type WWW = { w: WW }\ntype WWC = { w: WC }\n"
        "fn ww(n: Int) -> WW { return { w: { n: n } } }\n"
        "fn wc(n: Int) -> WC { return { c: Blue } }\n"
        "fn wwb(b: Bool) -> WWB { return { w: { b: b } } }\n"
        "fn www(n: Int) -> WWW { return { w: { w: { n: n } } } }\n"
        "fn wwc(n: Int) -> WWC { return { w: { c: Blue } } }\n")
    want = _unswept(reference, monkeypatch, ir, "Direct")["core_wat"]
    core = _core_input(reference, ir, "functions")
    got = emitted["canonical_core"](ir, "Direct", PACKAGE, core)
    assert got == want

    def cell(address):
        return f"(i32.wrap_i64 (i64.load {address}))"

    rv = "(local.get $rv)"
    for name, result, tail in [
        ("ww", "i64", f"(i64.load {cell(rv)})"),
        ("wc", "i32", f"(i32.load {cell(rv)})"),
        ("wwb", "i32", cell(cell(rv))),
        ("www", "i64", f"(i64.load {cell(cell(rv))})"),
        ("wwc", "i32", f"(i32.load {cell(cell(rv))})"),
    ]:
        wrapper = got[got.index(f'#{name}")'):].split(";;", 1)[0]
        assert wrapper.split("\n", 1)[0].endswith(f"(result {result})")
        assert f"\n    {tail})\n" in wrapper, name


def test_in_file_tests_pass(emitted):
    tests = emitted.get("REVL_TESTS")
    assert tests and len(tests) >= 4
    for entry in tests:
        fn = entry[-1] if isinstance(entry, tuple) else entry
        fn()

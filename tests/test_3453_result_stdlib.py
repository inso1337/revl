"""The stdlib RESULT module (issue #3453, docs/stdlib-2.0.md, stdlib/result.rvl).

Reading a `Result` used to take a full `match` \u2014 `r.unwrap_or(d)`, `r()?` and
`if let Ok(v) = r` are all rejected \u2014 so every read of a fallible call was
four lines and the `Err` arm quietly picked the default. stdlib/result.rvl is
the small pure-revl kit that reads a `Result` in one call:
`result_unwrap_or` (the `or 0` shape), `result_is_ok` (the test half),
`result_ok` (the payload as `Opt[T]`, for `??`), and `result_map` (map the
`Ok` payload, pass `Err` through).

Like stdlib/list.rvl the module is PURE revl built on the base
`match` / `Ok` / `Err` / `Some` / `None` surface \u2014 no `@py` block, so there
is nothing to defer per tier. The py tier is EXECUTED here (with the runtime's
own `Ok`/`Err` class shape), and the identical source runs on the ts tier and
prints the same proof string byte-for-byte. `result_map` takes a function
value, so a program reaching it refuses at emit on java / wasm
(docs/function-types.md \u00a74) \u2014 the same honestly-scoped subset as
list.rvl's map/filter/reduce; the other three take no function and emit on
py / ts / rust / go.

Checked here:
  * the module imports through `use` and the four functions reach the IR;
  * the module file is the documented surface;
  * the py tier EXECUTES the acceptance values from the issue:
    `result_unwrap_or(Err("x"), 0) == 0` and `result_unwrap_or(Ok(3), 0) == 3`;
  * the same proof string on the py AND ts tiers (`0,3,T,3,-1,3,boom`);
  * emit smoke on py/ts/rust/go; loud refusal on java/wasm.
"""

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402

STDLIB = ROOT / "stdlib" / "result.rvl"

#: a consumer using all four helpers, in the shape ported operator code
#: reaches for them \u2014 the acceptance values from the issue are the two
#: `accept_unwrap_*` functions.
CONSUMER = """\
use "stdlib/result.rvl" { result_unwrap_or, result_is_ok, result_ok, result_map }

fn uo(r: Result[Int, Str], d: Int) -> Int { return result_unwrap_or(r, d) }
fn accept_unwrap_err() -> Int { return result_unwrap_or(Err("x"), 0) }
fn accept_unwrap_ok() -> Int { return result_unwrap_or(Ok(3), 0) }
fn accept_is_ok() -> Bool { return result_is_ok(Ok(3)) && !result_is_ok(Err("x")) }
fn accept_ok_present() -> Int { return result_ok(Ok(3)) ?? -1 }
fn accept_ok_absent() -> Int { return result_ok(Err("x")) ?? -1 }
fn accept_map_ok() -> Str { return match result_map(Ok(3), (v: Int) => v.to_str()) { Ok(s) => s, Err(_) => "err" } }
fn accept_map_err() -> Str { return match result_map(Err("boom"), (v: Int) => v.to_str()) { Ok(_) => "ok", Err(e) => e } }
"""

#: one proof string rendered INSIDE revl (`.to_str()`, `+`, `match`, `??`),
#: so the py/ts parity check crosses no host value boundary \u2014 the emitted
#: `proof()` returns a Str both tiers print and compare verbatim:
#:   unwrap Err->0, unwrap Ok->3, is_ok->T, ok(Ok(3))->3, ok(Err)->-1,
#:   map(Ok(3))->"3", map(Err)->"boom"
PROOF = """\
use "stdlib/result.rvl" { result_unwrap_or, result_is_ok, result_ok, result_map }

pub fn proof() -> Str {
  let ue: Int = result_unwrap_or(Err("x"), 0)
  let uo: Int = result_unwrap_or(Ok(3), 0)
  let io: Bool = result_is_ok(Ok(3)) && !result_is_ok(Err("x"))
  let op: Int = match result_ok(Ok(3)) { Some(v) => v, None => -1 }
  let oa: Int = match result_ok(Err("x")) { Some(v) => v, None => -1 }
  let mo: Str = match result_map(Ok(3), (v: Int) => v.to_str()) { Ok(s) => s, Err(_) => "err" }
  let me: Str = match result_map(Err("boom"), (v: Int) => v.to_str()) { Ok(_) => "ok", Err(e) => e }
  return ue.to_str() + "," + uo.to_str() + "," + (io ? "T" : "F") + "," + op.to_str() + "," + oa.to_str() + "," + mo + "," + me
}
"""

PROOF_VALUE = "0,3,T,3,-1,3,boom"


def _compile(main_src: str):
    # the module resolves relative to the importing file, so the stdlib file
    # sits beside the consumer fixture (its repo content is pinned by
    # test_module_file_is_the_documented_surface)
    d = Path(tempfile.mkdtemp())
    (d / "stdlib").mkdir()
    (d / "stdlib" / "result.rvl").write_text(STDLIB.read_text(encoding="utf-8"),
                                             encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(main_src, encoding="utf-8")
    return compile_files([str(main)])


@pytest.fixture(scope="module")
def consumer_ir():
    return _compile(CONSUMER)


# ---------------------------------------------------------------- the module

def test_module_imports_and_functions_reach_the_ir(consumer_ir):
    names = {f["name"] for f in consumer_ir["functions"]}
    assert {"result_unwrap_or", "result_is_ok", "result_ok", "result_map"} <= names
    # PURE revl: no @py externs are introduced by the kit
    assert consumer_ir.get("externs", []) == []


def test_module_file_is_the_documented_surface():
    text = STDLIB.read_text(encoding="utf-8")
    assert "pub fn result_unwrap_or[T, E](r: Result[T, E], d: T) -> T" in text
    assert "pub fn result_is_ok[T, E](r: Result[T, E]) -> Bool" in text
    assert "pub fn result_ok[T, E](r: Result[T, E]) -> Opt[T]" in text
    assert "pub fn result_map[T, U, E](r: Result[T, E], f: (T) -> U) -> Result[U, E]" in text


# ---------------------------------------------------------------- py tier

def _exec_python(ir: dict):
    spec = importlib.util.spec_from_file_location(
        "pyemit_result_3453", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    # the runtime's own Ok/Err shape (backends/python/runtime.py): both carry
    # the payload in `.value` \u2014 the emitted `match` reads `match.value` on
    # either arm
    class Ok:
        def __init__(self, value=None):
            self.value = value

    class Err:
        def __init__(self, value=None):
            self.value = value

    stub.Ok = Ok
    stub.Err = Err
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "result_3453.py", "exec"), namespace)
    finally:
        if previous is not None:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def ns(consumer_ir):
    return _exec_python(consumer_ir)


# ---- the acceptance values from the issue ----------------------------------

def test_unwrap_or_err_returns_the_default(ns):
    assert ns["accept_unwrap_err"]() == 0  # result_unwrap_or(Err("x"), 0) == 0


def test_unwrap_or_ok_returns_the_value(ns):
    assert ns["accept_unwrap_ok"]() == 3  # result_unwrap_or(Ok(3), 0) == 3


def test_unwrap_or_through_a_wrapper(ns):
    # called with real Result values built through the runtime classes
    assert ns["uo"](ns["Err"]("x"), 0) == 0
    assert ns["uo"](ns["Ok"](3), 0) == 3
    assert ns["uo"](ns["Ok"](41), 0) == 41
    assert ns["uo"](ns["Err"]("x"), 99) == 99


def test_is_ok(ns):
    assert ns["accept_is_ok"]() is True
    assert ns["result_is_ok"](ns["Ok"](1)) is True
    assert ns["result_is_ok"](ns["Err"]("e")) is False


def test_result_ok_is_some_on_ok_none_on_err(ns):
    assert ns["accept_ok_present"]() == 3   # Some(3) ?? -1
    assert ns["accept_ok_absent"]() == -1   # None ?? -1


def test_result_map_maps_ok_and_passes_err(ns):
    assert ns["accept_map_ok"]() == "3"     # Ok(3) -> Ok("3")
    assert ns["accept_map_err"]() == "boom"  # Err passes through untouched


# ---------------------------------------------------------------- py + ts parity

def test_proof_py():
    ns = _exec_python(_compile(PROOF))
    assert ns["proof"]() == PROOF_VALUE


def _emit(backend: str, ir: dict) -> str:
    path = str(ROOT / "backends" / backend)
    sys.path.insert(0, path)
    try:
        spec = importlib.util.spec_from_file_location(
            f"emit_{backend}_3453", ROOT / "backends" / backend / "emit.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        out = module.emit(ir)
        return "\n".join(out.values()) if isinstance(out, dict) else str(out)
    finally:
        sys.path.remove(path)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_proof_ts_matches_py():
    """The identical source runs on the ts tier and prints the SAME string \u2014
    the whole kit is portable across the py and ts tiers, byte-for-byte on the
    rendered result (the acceptance values included)."""
    ir = _compile(PROOF)
    py_out = _exec_python(ir)["proof"]()
    code = _emit("typescript", ir)
    d = Path(tempfile.mkdtemp())
    (d / "runtime.ts").write_text("export const host: any = {};\n", encoding="utf-8")
    pkg = d / "pkg"
    pkg.mkdir()
    (pkg / "mod.ts").write_text(code + "\nconsole.log(proof());\n", encoding="utf-8")
    proc = subprocess.run(  # noqa: S603
        ["node", str(pkg / "mod.ts")], capture_output=True, text=True)
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}"
    ts_out = proc.stdout.strip().splitlines()[-1]
    assert ts_out == py_out == PROOF_VALUE


# ------------------------------------------------ honest per-tier emit coverage

def test_emits_on_py_ts_rust_go():
    """The pure-revl kit lowers on the four tiers that can carry a function
    value in parameter position."""
    ir = _compile(PROOF)
    for tier in ("python", "typescript", "rust", "go"):
        out = _emit(tier, ir)
        assert out, f"{tier} produced no output"
        assert "result_unwrap_or" in out, f"{tier} dropped the kit"


@pytest.mark.parametrize("tier", ["java", "wasm"])
def test_refused_on_java_wasm(tier):
    """java and wasm cannot represent the kit's generic / function-value
    shapes, so a program that reaches the module refuses at EMIT (loudly, not
    silently) on those two tiers \u2014 the honestly-scoped subset."""
    ir = _compile(PROOF)
    with pytest.raises(Exception):
        _emit(tier, ir)

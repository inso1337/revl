"""An extern's returned `Int` is range-checked where it enters (#3441).

`Int` is 64-bit and traps on overflow inside revl, but the host body of an
extern could return one outside that range and the boundary accepted it: it
faulted at the next revl arithmetic on it, far from the cause, and on the ts
tier (a `bigint`) a program that never did arithmetic on it never faulted at
all. The declared return type is the contract at the boundary, so the value is
now refused where it enters, naming the extern, on both tiers.

Covered: a bare `Int`, and the `Int`s inside a returned `List`, `Map`, `Opt` and
record. Not covered (stated, not claimed): a variant or `Result` payload.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from _backend_import import backend_emitter  # noqa: E402
from revl import compile_source  # noqa: E402

PY = backend_emitter("python")
TS = backend_emitter("typescript")
GENERATED = ROOT / "backends" / "typescript" / "tests" / "generated"

I64_MAX = 2 ** 63 - 1
I64_MIN = -(2 ** 63)


def _text(emitted) -> str:
    if isinstance(emitted, dict):
        return "\n".join(v for v in emitted.values() if isinstance(v, str))
    return str(emitted)


def _py_module(source: str) -> tuple:
    text = _text(PY.emit(compile_source(source, "extern_int_3441.rvl")))
    ns: dict = {}
    exec(compile(text, "<extern_int_3441>", "exec"), ns)
    return ns, text


def _py_extern(returns: str, body: str, types: str = "") -> tuple:
    source = (f"{types}\nextern pure fn host() -> {returns} = @py {{ {body} }}\n")
    return _py_module(source)


# --- py tier ----------------------------------------------------------------


def test_py_the_issue_example_fails_at_the_boundary_naming_the_extern():
    ns, _ = _py_module(
        "extern pure fn host_prime() -> Int = @py { return 2**255 - 19 }\n")
    with pytest.raises(OverflowError) as err:
        ns["host_prime"]()
    assert "host_prime" in str(err.value)
    assert "64-bit" in str(err.value)


def test_py_two_to_the_63_fails_and_the_range_edges_pass():
    for value, ok in ((2 ** 63, False), (I64_MAX, True), (I64_MIN, True),
                      (I64_MIN - 1, False), (0, True)):
        ns, _ = _py_extern("Int", f"return {value}")
        if ok:
            assert ns["host"]() == value
        else:
            with pytest.raises(OverflowError, match="`host`"):
                ns["host"]()


def test_py_a_bool_is_not_an_int_and_is_left_alone():
    ns, _ = _py_extern("Int", "return True")
    assert ns["host"]() is True


def test_py_list_of_int():
    ns, _ = _py_extern("List[Int]", f"return [1, {2 ** 64}]")
    with pytest.raises(OverflowError, match="`host`"):
        ns["host"]()
    ns, _ = _py_extern("List[Int]", f"return [1, {I64_MAX}]")
    assert ns["host"]() == [1, I64_MAX]


def test_py_map_values_and_keys():
    ns, _ = _py_extern("Map[Str, Int]", f"return {{'a': {2 ** 64}}}")
    with pytest.raises(OverflowError, match="`host`"):
        ns["host"]()
    ns, _ = _py_extern("Map[Int, Str]", f"return {{{2 ** 64}: 'a'}}")
    with pytest.raises(OverflowError, match="`host`"):
        ns["host"]()
    ns, _ = _py_extern("Map[Str, Int]", "return {'a': 1}")
    assert ns["host"]() == {"a": 1}


def test_py_opt_absent_and_present():
    ns, _ = _py_extern("Opt[Int]", "return None")
    assert ns["host"]() is None
    ns, _ = _py_extern("Opt[Int]", f"return {2 ** 64}")
    with pytest.raises(OverflowError, match="`host`"):
        ns["host"]()


RECORD = "type Pt = { x: Int, y: Str }\ntype Wrap = { pts: List[Pt], n: Int }\n"


def test_py_record_field_nested_in_a_list_in_a_record():
    ns, _ = _py_extern("Pt", f"return {{'x': {2 ** 70}, 'y': 'a'}}", RECORD)
    with pytest.raises(OverflowError, match="`host`"):
        ns["host"]()
    ns, _ = _py_extern(
        "Wrap", f"return {{'pts': [{{'x': 1, 'y': 'a'}}, {{'x': {2 ** 70}, 'y': 'b'}}], 'n': 1}}",
        RECORD)
    with pytest.raises(OverflowError, match="`host`"):
        ns["host"]()
    ns, _ = _py_extern("Wrap", "return {'pts': [{'x': 1, 'y': 'a'}], 'n': 2}", RECORD)
    assert ns["host"]()["n"] == 2


def test_py_a_generic_record_row_binds_its_parameter():
    """A generic record's class does not import on this tier (its annotation
    names the parameter, a separate defect), so the row the emitter derives is
    pinned from the emitted text: `T` is bound to the spelled argument."""
    types = "type Box[T] = { v: T, n: Int }\n"
    src = lambda ret: (f"{types}\nextern pure fn host() -> {ret} = @py {{ return None }}\n")
    text = _text(PY.emit(compile_source(src("Box[Int]"), "extern_int_3441.rvl")))
    assert "_REVL_EXTERN_INT_RECORDS = {'Box[Int]': {'v': ('i',), 'n': ('i',)}}" in text
    assert "@_revl_extern_int('host', ('r', 'Box[Int]'))" in text
    text = _text(PY.emit(compile_source(src("Box[Str]"), "extern_int_3441.rvl")))
    assert "_REVL_EXTERN_INT_RECORDS = {'Box[Str]': {'n': ('i',)}}" in text
    text = _text(PY.emit(compile_source(src("Box[List[Int]]"), "extern_int_3441.rvl")))
    assert "{'Box[List[Int]]': {'v': ('l', ('i',)), 'n': ('i',)}}" in text


def test_py_a_recursive_record_terminates():
    types = "type Tree = { kids: List[Tree], w: Int }\n"
    ns, _ = _py_extern(
        "Tree", f"return {{'kids': [{{'kids': [], 'w': {2 ** 64}}}], 'w': 1}}", types)
    with pytest.raises(OverflowError, match="`host`"):
        ns["host"]()


def test_py_an_async_extern_is_checked_after_the_await():
    import asyncio
    source = f"extern emission async fn host() -> Int = @py {{ return {2 ** 63} }}\n"
    ns, _ = _py_module(source)
    with pytest.raises(OverflowError, match="`host`"):
        asyncio.run(ns["host"]())


def test_py_a_wrapped_extern_keeps_its_name():
    ns, _ = _py_extern("Int", "return 1")
    assert ns["host"].__name__ == "host"


def test_py_externs_that_cannot_hold_an_int_are_untouched():
    """`Str`, `Float`, `Int32`, `Bool` and an `Int`-free record carry no check
    and no helper: those modules are byte-identical to before."""
    for returns, body in (("Str", "return 'x'"), ("Float", f"return {2.0 ** 70}"),
                          ("Int32", "return 1"), ("Bool", "return True"),
                          ("List[Str]", "return []")):
        ns, text = _py_extern(returns, body)
        assert "_revl_extern_int" not in text, returns
    ns, text = _py_extern("Float", f"return {2 ** 70}")
    assert ns["host"]() == 2 ** 70
    assert "_revl_extern_int" not in text


def test_py_the_call_inside_revl_faults_at_the_call_not_at_the_arithmetic():
    source = (
        "extern pure fn host_prime() -> Int = @py { return 2**255 - 19 }\n"
        "pub fn f() -> Int { return host_prime() - 1 }\n")
    ns, _ = _py_module(source)
    with pytest.raises(OverflowError) as err:
        ns["f"]()
    assert "host_prime" in str(err.value)


# --- ts tier ----------------------------------------------------------------


def _node_ok() -> bool:
    node = shutil.which("node")
    if node is None:
        return False
    out = subprocess.run([node, "--version"], capture_output=True, text=True).stdout
    try:
        return int(out.strip().lstrip("v").split(".")[0]) >= 22
    except ValueError:
        return False


needs_node = pytest.mark.skipif(
    not _node_ok(), reason="node >= 22 (type stripping) is the ts tier's runtime proof")


def _ts_source(returns: str, body: str, types: str = "") -> str:
    return (f"{types}\nextern pure fn from_host() -> {returns}\n"
            f"  = @py {{ return None }}\n  = @ts {{ {body} }}\n")


def _ts_run(source: str, call: str = "from_host()") -> str:
    """Emit `source` for the ts tier, call it under node, print the outcome."""
    GENERATED.mkdir(parents=True, exist_ok=True)
    path = GENERATED / "extern_int_3441.ts"
    driver = (
        "try {\n"
        f"  const v = {call}\n"
        "  console.log('OK ' + String(v))\n"
        "} catch (e) {\n"
        "  console.log('THREW ' + (e as Error).name + ': ' + (e as Error).message)\n"
        "}\n")
    try:
        path.write_text(
            _text(TS.emit(compile_source(source, "extern_int_3441.rvl"),
                          runtime_import="../../runtime.ts")) + driver,
            encoding="utf-8")
        proc = subprocess.run(["node", str(path)], cwd=ROOT / "backends" / "typescript",
                              capture_output=True, text=True, timeout=300)
    finally:
        path.unlink(missing_ok=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout.strip()


@needs_node
def test_ts_two_to_the_63_fails_at_the_boundary_naming_the_extern():
    out = _ts_run(_ts_source("Int", "return 2n ** 63n"))
    assert out.startswith("THREW RangeError:"), out
    assert "`from_host`" in out and "64-bit" in out


@needs_node
def test_ts_the_range_edges_and_a_number_body_pass():
    assert _ts_run(_ts_source("Int", "return 2n ** 63n - 1n")) == f"OK {I64_MAX}"
    assert _ts_run(_ts_source("Int", "return -(2n ** 63n)")) == f"OK {I64_MIN}"
    assert _ts_run(_ts_source("Int", "return Math.floor(41.5) + 1")) == "OK 42"


@needs_node
def test_ts_a_program_that_never_does_arithmetic_is_refused_too():
    """The tiers agreed on nothing before: py faulted at the next arithmetic,
    ts accepted a value it only compared, stored or printed."""
    out = _ts_run(_ts_source("Int", "return 2n ** 255n - 19n"))
    assert out.startswith("THREW RangeError:"), out
    assert "`from_host`" in out


@needs_node
def test_ts_list_map_opt_and_record():
    big = "2n ** 64n"
    assert _ts_run(_ts_source("List[Int]", f"return [1n, {big}]")).startswith("THREW")
    assert _ts_run(_ts_source("List[Int]", "return [1n, 2n]")) == "OK 1,2"
    assert _ts_run(_ts_source("Map[Str, Int]", f"return new Map([['a', {big}]])")
                   ).startswith("THREW")
    assert _ts_run(_ts_source("Opt[Int]", "return undefined")) == "OK undefined"
    assert _ts_run(_ts_source("Opt[Int]", f"return {big}")).startswith("THREW")
    assert _ts_run(_ts_source("Pt", f"return {{ x: {big}, y: 'a' }}", RECORD)
                   ).startswith("THREW")
    assert _ts_run(_ts_source("Pt", "return { x: 1n, y: 'a' }", RECORD)
                   ) == "OK [object Object]"


def test_ts_externs_that_cannot_hold_an_int_carry_no_check():
    for returns, body in (("Str", "return 'x'"), ("Float", "return 1.5"),
                          ("Int32", "return 1"), ("Bool", "return true")):
        text = _text(TS.emit(compile_source(
            _ts_source(returns, body), "extern_int_3441.rvl")))
        assert "revlExternInts" not in text, returns


def test_ts_the_wrapper_names_the_extern():
    text = _text(TS.emit(compile_source(
        _ts_source("Int", "return 1n"), "extern_int_3441.rvl")))
    assert 'revlExternInts("from_host", revlToBigInt(' in text

"""issue #3904: an anonymous record literal matching no declared record refuses
selfhost/compile.rvl on the rust tier.

The rust reference refused the whole capstone file on
`{ kind: "__await__", expr: fields }` in emit_py.rvl's `colour` (and the other
small IR-node wrapper literals in the emitter siblings' test fixtures):
"cannot infer Rust struct type for record literal with fields ['expr', 'kind']:
no record declares exactly those fields". Python and TypeScript emit the file
(records are dicts / structural there); rust needs a nominal struct per shape.

The fix declares the wrapper shapes once in `selfhost/emit_shared.rvl` (every
emitter sibling imports it), so each literal's field set uniquely owns a
declared record and the rust tier can name its struct. With those resolved,
compile.rvl::rust then reached the NEXT structural gap - functional record
update `{r | f = e}` in emit_ts.rvl - which the rust backend refused outright
(issue #3830's rust half); this PR lowers it to Rust's struct-update syntax
`Foo { f: e, ..base }`, so compile.rvl::rust now emits.

An anonymous literal whose field set matches NO declared record still refuses
with the named field set (the other half of the issue's expected behavior), and
that refusal is pinned here too.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files  # noqa: E402
from revl.placement import backend_emit_module  # noqa: E402


def _emit(path: str, tier: str) -> str:
    ir = compile_files([str(ROOT / path)])
    out = backend_emit_module(tier).emit(ir)
    return "\n".join(out.values()) if isinstance(out, dict) else str(out)


def _emit_src(source: str, tier: str, tmp_path: Path) -> str:
    src = tmp_path / "m.rvl"
    src.write_text(source, encoding="utf-8")
    ir = compile_files([str(src)])
    out = backend_emit_module(tier).emit(ir)
    return "\n".join(out.values()) if isinstance(out, dict) else str(out)


def test_compile_rvl_rust_emits():
    out = _emit("selfhost/compile.rvl", "rust")
    # the declared wrapper structs are emitted ...
    assert "struct AwaitWrap" in out
    assert "struct NodeId" in out
    # ... the `__await__` literal builds one ...
    assert 'AwaitWrap { kind: String::from("__await__")' in out
    # ... and the functional record updates from emit_ts.rvl lower to
    # struct-update syntax (issue #3830 rust half).
    assert "..sync_base }" in out


def test_emit_py_rvl_rust_emits_and_names_the_await_wrapper():
    out = _emit("selfhost/emit_py.rvl", "rust")
    assert "struct AwaitWrap" in out
    assert 'AwaitWrap { kind: String::from("__await__")' in out


def test_emit_ts_rvl_rust_emits_with_struct_update():
    out = _emit("selfhost/emit_ts.rvl", "rust")
    assert "..sync_base }" in out


def test_other_tiers_still_emit_compile_rvl():
    for tier in ("python", "typescript"):
        out = _emit("selfhost/compile.rvl", tier)
        assert len(out) > 1000


def test_record_update_lowers_to_rust_struct_update(tmp_path):
    out = _emit_src(
        "type Cfg = { a: Int, b: Str }\n"
        "fn bump(c: Cfg) -> Cfg { return { c | a = c.a + 1 } }\n"
        "fn get(c: Cfg) -> Str { return c.b }\n",
        "rust", tmp_path)
    assert "pub struct Cfg" in out
    assert "Cfg { a: " in out and "..c" in out


def test_anonymous_literal_with_no_declared_record_still_refuses(tmp_path):
    with pytest.raises(Exception) as exc:
        _emit_src("fn f() -> Any { return { zzz: 1, yyy: 2 } }\n", "rust", tmp_path)
    msg = str(exc.value)
    assert "cannot infer Rust struct type for record literal" in msg
    assert "'yyy'" in msg and "'zzz'" in msg


def test_record_update_on_undeclared_base_refuses(tmp_path):
    with pytest.raises(Exception) as exc:
        _emit_src(
            "fn f(x: Any) -> Any { return { x | a = 1 } }\n", "rust", tmp_path)
    assert "record update" in str(exc.value)

"""Issue #4113: a revl `Map` read through `stdlib/value.rvl` on the ts tier.

A `Map` is a `dict` on py, so every record reader answers for it. On ts it is a
JS `Map`, whose entries are not own properties: `value_kind` said "record" while
`value_opt`, `value_field`, `value_has`, `value_has_key`, `value_keys`,
`value_children` and `value_len` all read it as empty. `selfhost/emit_py.rvl`
rebuilds the IR document as a `Map`, so on ts it lost `ir_version` and more.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files  # noqa: E402
from _backend_import import backend_emitter  # noqa: E402
from _node_capability import node_ts_skip_reason  # noqa: E402

VALUE = "stdlib/value.rvl"

SOURCE = """\
use "stdlib/value.rvl" {
  value_kind, value_field, value_opt, value_has, value_has_key, value_keys,
  value_children, value_len, value_int, value_is_null
}

fn doc() -> Map[Str, Any] {
  let inner: Map[Str, Int] = Map.empty().set("deep", 7)
  let empty: Map[Str, Any] = Map.empty()
  return empty.set("z", 3).set("a", inner).set("gone", value_field(1, "x"))
}

fn yn(b: Bool) -> Str { return b ? "y" : "n" }

pub fn kind() -> Str { return value_kind(doc()) }
pub fn opt() -> Str { return `${value_int(value_opt(doc(), "z") ?? 1)}` }
pub fn opt_absent() -> Str { return `${value_int(value_opt(doc(), "size") ?? 1)}` }
pub fn opt_null() -> Str { return `${value_int(value_opt(doc(), "gone") ?? 1)}` }
pub fn nested() -> Str { return `${value_int(value_field(value_field(doc(), "a"), "deep"))}` }
pub fn field_absent() -> Str { return value_is_null(value_field(doc(), "size")) ? "null" : "set" }
pub fn has() -> Str {
  let d = doc()
  return `${yn(value_has(d, "z"))}${yn(value_has(d, "gone"))}${yn(value_has(d, "size"))}`
}
pub fn has_key() -> Str {
  let d = doc()
  return `${yn(value_has_key(d, "z"))}${yn(value_has_key(d, "gone"))}${yn(value_has_key(d, "size"))}`
}
pub fn keys() -> Str { return value_keys(doc()).join(",") }
pub fn children() -> Str {
  var out: List[Str] = []
  for (c of value_children(doc())) { out = out.push(value_kind(c)) }
  return out.join(",")
}
pub fn count() -> Str { return `${value_len(doc())}` }
"""

CASES = {
    "kind": "record",
    "opt": "3",
    "opt_absent": "1",
    "opt_null": "1",
    "nested": "7",
    "field_absent": "null",
    "has": "ynn",
    "has_key": "yyn",
    "keys": "z,a,gone",
    "children": "int,record,null",
    "count": "3",
}

#: the self-host's py emitter over one reference IR document
WORKER = f"""\
use "{ROOT}/selfhost/emit_py.rvl" {{ emit_py_src }}
use "{ROOT}/stdlib/json.rvl" {{ json_parse }}
pub fn drive(ir: Str) -> Str {{ return emit_py_src(json_parse(ir)) }}
"""

_NO_NODE = node_ts_skip_reason("node not on PATH")
needs_node = pytest.mark.skipif(_NO_NODE is not None, reason=_NO_NODE or "")


def _compile(tmp_path, source):
    doc = tmp_path / "main.rvl"
    doc.write_text(source.replace(f'"{VALUE}"', f'"{ROOT / VALUE}"'), encoding="utf-8")
    return compile_files([str(doc)])


def _node(tmp_path, module, tail, *args):
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    # the used modules' own `test` blocks import vitest; they do not run here
    vitest = tmp_path / "node_modules" / "vitest"
    vitest.mkdir(parents=True)
    (vitest / "package.json").write_text('{"type": "module", "main": "index.js"}', encoding="utf-8")
    (vitest / "index.js").write_text(
        "export const it = () => {};\nexport const expect = () => ({});\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    main = pkg / "mod.ts"
    main.write_text(module + "\n" + tail + "\n", encoding="utf-8")
    proc = subprocess.run(["node", str(main), *args], capture_output=True,
                          text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr[-2000:]
    return proc.stdout


def test_the_py_tier_reads_a_map_as_a_record(tmp_path):
    code = backend_emitter("python").emit(_compile(tmp_path, SOURCE))
    (tmp_path / "runtime.py").write_text(
        "def __getattr__(n):\n    return lambda *a, **k: None\n", encoding="utf-8")
    main = tmp_path / "mod.py"
    main.write_text(code + "".join(f"\nprint({n}())" for n in CASES) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, str(main)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert dict(zip(CASES, proc.stdout.splitlines())) == CASES


@needs_node
def test_the_ts_tier_reads_a_map_as_a_record(tmp_path):
    code = backend_emitter("typescript").emit(_compile(tmp_path, SOURCE))
    out = _node(tmp_path, code, "".join(f"\nconsole.log({n}())" for n in CASES))
    assert dict(zip(CASES, out.splitlines())) == CASES


@needs_node
@pytest.mark.parametrize("name", ["arith", "streams"])
def test_the_self_host_on_ts_emits_the_reference_py(tmp_path, name):
    """`arith` loses `ir_version` and the Int prelude without the value readers;
    `streams` passes a `Map` (the event schema) to the `py_repr` host body."""
    ir = compile_files([str(ROOT / f"tests/fixtures/emit_py_corpus/{name}.rvl")])
    doc = tmp_path / "ir.json"
    doc.write_text(json.dumps(ir), encoding="utf-8")
    code = backend_emitter("typescript").emit(_compile(tmp_path, WORKER))
    out = _node(
        tmp_path, "import { readFileSync as __rf } from 'node:fs';\n" + code,
        "process.stdout.write(drive(__rf(process.argv[2], 'utf8')));", str(doc))
    assert out == backend_emitter("python").emit(ir)

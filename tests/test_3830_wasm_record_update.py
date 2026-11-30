"""The wasm tier emits functional record update `{r | f = e}` (issue #3830).

WHAT WAS REFUSED. `record_update` (docs/records.md §2) had a lowering on the
python and typescript tiers and a named refusal on wasm, on both emit paths
(the v3 `functions` module and the component module), so a record-updating
program could not reach the tier at all.

WHAT IS EMITTED NOW. The base is lowered once and handed to `$record_clone`
with its byte size (`8 * field_count`): a fresh `$alloc` plus a `memory.copy`
of every slot. The clone's pointer lands on the same depth-indexed scratch a
record literal's base pointer uses; each replacement is then widened into its
declared slot in source order, and the scratch is the value. The base is never
written, so a replacement that reads it sees the un-updated record, and the
helper is swept out of every module that never updates a record.

Checked here:
  * both emit paths emit `(call $record_clone` and carry the helper once;
  * a document with no update keeps its preamble free of the helper;
  * on wasmtime: the updated value, the untouched base, several updates
    reading one base, the evaluation order (base first, then each
    replacement left to right), read off the trap kind when two operands
    fault differently, a parameter spelled like the clone's scratch, and the
    component module's provide methods.
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402
from _backend_import import backend_emitter  # noqa: E402

EMIT = backend_emitter("wasm")

FN_SRC = """
type Point = { x: Int, y: Int }
type Item = { id: Int, tag: Str, hot: Bool }

fn updated() -> Int {
  let p = { x: 1, y: 2 }
  let q = { p | x = 10 }
  return q.x * 100 + q.y
}

fn baseUnchanged() -> Int {
  let p = { x: 1, y: 2 }
  let q = { p | x = 10 }
  return p.x * 100 + p.y
}

fn sameBase() -> Int {
  let p = { x: 1, y: 2 }
  let q = { p | x = p.y, y = p.x }
  return q.x * 10 + q.y
}

fn mixedKinds() -> Int {
  let it = { id: 1, tag: "ab", hot: false }
  let j = { it | tag = "xyz", hot = !it.hot }
  return it.tag.length() * 100 + j.tag.length() * 10 + (j.hot ? 1 : 0)
}

fn baseFirst(k: Int, n: Int) -> Int {
  let pts = [{ x: 1, y: 2 }]
  let q = { pts[k] | x = 7 % n }
  return q.x
}

fn leftToRight(n: Int, k: Int) -> Int {
  let xs = [3]
  let p = { x: 1, y: 2 }
  let q = { p | x = 7 % n, y = xs[k] }
  return q.x + q.y
}

fn clash(__revl_tmp: Int) -> Int {
  let p = { x: 1, y: 2 }
  let q = { p | x = __revl_tmp }
  return q.x * 10 + q.y
}
"""

COMPONENT_SRC = """
type Point = { x: Int, y: Int }
service Mover {
  fn bump(a: Int) -> Int
  fn clash(__revl_tmp: Int) -> Int
}
component MoverImpl provides mover: Mover {
  provide mover {
    fn bump(a: Int) -> Int {
      let q = { { x: a, y: 1 } | x = a + 1 }
      return q.x
    }
    fn clash(__revl_tmp: Int) -> Int {
      let p = { x: 1, y: 2 }
      let q = { p | x = __revl_tmp }
      return q.x * 10 + q.y
    }
  }
}
"""

PLAIN_SRC = """
type Point = { x: Int, y: Int }
fn mk(a: Int) -> Int {
  let p = { x: a, y: 1 }
  return p.x
}
"""

HELPER = re.compile(r"\(func \$record_clone ")


def _wat(src: str) -> str:
    modules = EMIT.emit(compile_source(src))
    return "\n".join(str(v) for v in modules.values())


def test_fn_path_emits_record_update():
    wat = _wat(FN_SRC)
    assert "(call $record_clone (local.get $l_p) (i32.const 16))" in wat, wat
    assert len(HELPER.findall(wat)) == 1, wat


def test_component_path_emits_record_update():
    wat = _wat(COMPONENT_SRC)
    assert "(call $record_clone" in wat, wat
    assert len(HELPER.findall(wat)) == 1, wat


def test_helper_is_swept_from_a_module_that_never_updates():
    assert "$record_clone" not in _wat(PLAIN_SRC)


needs_wasmtime = pytest.mark.skipif(
    shutil.which("wasmtime") is None, reason="wasmtime not installed")


@pytest.fixture(scope="module")
def module(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("recupdate") / "recupdate.wat"
    path.write_text(_wat(FN_SRC), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def component(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("recupdate") / "mover.wat"
    modules = EMIT.emit(compile_source(COMPONENT_SRC))
    path.write_text(str(modules["MoverImpl"]), encoding="utf-8")
    return path


def _invoke(module: Path, fn: str, *args: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["wasmtime", "--invoke", fn, str(module), *map(str, args)],
        capture_output=True, text=True, timeout=60)


def _value(module: Path, fn: str, *args: int) -> int:
    out = _invoke(module, fn, *args)
    assert out.returncode == 0, out.stderr
    return int(out.stdout.strip().splitlines()[-1])


def _trap(module: Path, fn: str, *args: int) -> str:
    out = _invoke(module, fn, *args)
    assert out.returncode != 0, out.stdout
    return out.stderr


@needs_wasmtime
def test_updated_field_is_replaced(module):
    assert _value(module, "updated") == 1002


@needs_wasmtime
def test_base_is_untouched(module):
    assert _value(module, "baseUnchanged") == 102


@needs_wasmtime
def test_several_updates_read_the_same_base(module):
    # `{p | x = p.y, y = p.x}` never observes `{p | x = p.y}` (§2)
    assert _value(module, "sameBase") == 21


@needs_wasmtime
def test_str_and_bool_fields_update(module):
    assert _value(module, "mixedKinds") == 231


@needs_wasmtime
def test_base_is_evaluated_before_the_replacements(module):
    # an out-of-range index faults as `unreachable`, `% 0` as a divide by zero:
    # with both operands faulting, the base's trap is the one reported
    assert "unreachable" in _trap(module, "baseFirst", 5, 0)
    assert "integer divide by zero" in _trap(module, "baseFirst", 0, 0)
    assert _value(module, "baseFirst", 0, 2) == 1


@needs_wasmtime
def test_replacements_are_evaluated_left_to_right(module):
    assert "integer divide by zero" in _trap(module, "leftToRight", 0, 9)
    assert "unreachable" in _trap(module, "leftToRight", 2, 9)
    assert _value(module, "leftToRight", 2, 0) == 4


@needs_wasmtime
def test_scratch_steps_aside_for_a_parameter_of_its_name(module):
    # the clone's scratch is minted clear of every user identifier
    # (`$__revl_tmp_1` beside the parameter `$p___revl_tmp`)
    assert _value(module, "clash", 7) == 72


@needs_wasmtime
def test_component_method_updates_a_record(component):
    assert _value(component, "provide:mover.bump", 5) == 6


@needs_wasmtime
def test_component_scratch_steps_aside_for_a_parameter_of_its_name(component):
    # the component path mints the method's scratch the same way
    assert _value(component, "provide:mover.clash", 7) == 72

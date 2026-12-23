"""Issue #4043: `Bytes.concat` on the ts tier.

`concat` belongs to Str, List and Bytes and its IR node carries no receiver
type. The emitter wrote `x.concat(y)` for all three, and a `Uint8Array` has no
such method. `revlConcat` dispatches at run time, as `revlSlice` does.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_source  # noqa: E402
from _backend_import import backend_emitter  # noqa: E402

TSC = ROOT / "backends" / "typescript" / "node_modules" / ".bin" / "tsc"

SOURCE = """\
type Step = Go(Int) | Stop

pub fn bytes(x: Bytes, y: Bytes) -> Bytes { return x.concat(y) }
pub fn chained(x: Bytes, y: Bytes) -> Int { return x.concat(y).concat(x).length() }
pub fn optional(x: Opt[Bytes], y: Bytes) -> Opt[Bytes] { return x?.concat(y) }
pub fn text(x: Str) -> Str { return x.concat("-").concat(x) }
pub fn literal() -> Str { return "a".concat("b") }
pub fn list(x: List[Int], y: List[Int]) -> List[Int] { return x.concat(y).concat([9]) }
pub fn nested(x: List[List[Int]]) -> Int { return x.concat([[1, 2]]).length() }
pub fn steps(x: List[Step]) -> Int {
  let all = x.concat([Go(1), Stop])
  return all.length()
}
pub fn erased(x: Int) -> Int {
  let join = (a: List[Int]) => a.concat([x])
  return join([1, 2]).length()
}
"""

CASES = [
    ("bytes(new Uint8Array([1, 2]), new Uint8Array([3])).join()", "1,2,3"),
    ("bytes(new Uint8Array(), new Uint8Array([255])) instanceof Uint8Array", "true"),
    ("chained(new Uint8Array([1]), new Uint8Array([2, 3]))", "4"),
    ("optional(new Uint8Array([7]), new Uint8Array([8]))", "7,8"),
    ("optional(undefined, new Uint8Array([8]))", "undefined"),
    ('text("é😀")', "é😀-é😀"),
    ("literal()", "ab"),
    ("list([1n], [2n, 3n])", "1,2,3,9"),
    ("nested([[5n]])", "2"),
    ("steps([])", "2"),
    ("erased(3n)", "3"),
]


def _module() -> str:
    return backend_emitter("typescript").emit(compile_source(SOURCE))


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_concat_of_each_receiver_runs_under_node(tmp_path):
    (tmp_path / "runtime.ts").write_text("export const host = {};\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(
        _module() + "".join(f"\nconsole.log(String({e}))" for e, _ in CASES) + "\n",
        encoding="utf-8")
    proc = subprocess.run(["node", str(module)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [want for _, want in CASES]


@pytest.mark.skipif(shutil.which("node") is None or not TSC.exists(),
                    reason="tsc not installed in backends/typescript")
def test_the_helper_keeps_the_receiver_type(tmp_path):
    """`--strict`: the element type comes from the receiver, so an ADT literal
    argument is still checked against it."""
    (tmp_path / "runtime.ts").write_text("export const host: any = {}\n", encoding="utf-8")
    stub = tmp_path / "cordis.d.ts"
    stub.write_text('declare module "cordis" { export class Context {} }\n', encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / "mod.ts"
    module.write_text(_module(), encoding="utf-8")
    proc = subprocess.run(
        [str(TSC), "--strict", "--noEmit", "--target", "es2022", "--module", "nodenext",
         "--moduleResolution", "nodenext", "--allowImportingTsExtensions",
         str(stub), str(module)], capture_output=True, text=True, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout


def test_the_helper_is_emitted_only_where_concat_is_called():
    out = backend_emitter("typescript").emit(
        compile_source("pub fn f(x: List[Int]) -> List[Int] = x.push(1)"))
    assert "revlConcat" not in out

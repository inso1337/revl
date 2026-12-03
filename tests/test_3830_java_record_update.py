"""issue #3830 (java tier): functional record update `{r | f = e}` emits on java.

A java record is a `public static final class` whose constructor takes every
field in declaration order with `public final` fields, so the update lowers to
a fresh constructor call where a replaced field takes its update expression and
every other field reads the base:

    new Point(revlAdd(p.x, dx), p.y, "moved")

The base is untouched and every update expression reads it, in order
(docs/records.md §2/§6). `backends/java/emit.py` (`_expr`'s record_update arm,
with `_pin_record_targets` pinning the update's type from its base) and
`selfhost/emit_java.rvl` (`render_record_update`) emit the same bytes; the
corpus document tests/fixtures/emit_java_corpus/record_update.rvl is
byte-compared by the CORPUS sweep in test_selfhost_emit_java.py.

javac is not installed in every sandbox, so the compile/run half skips without
it; the spelling and byte-agreement are pinned regardless.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tools", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files  # noqa: E402
from revl.placement import backend_emit_module  # noqa: E402

JAVAC = shutil.which("javac")
JAVA = shutil.which("java")

CORPUS = ROOT / "tests" / "fixtures" / "emit_java_corpus" / "record_update.rvl"


def _emit_java(source: str, tmp_path: Path) -> str:
    src = tmp_path / "m.rvl"
    src.write_text(source, encoding="utf-8")
    ir = compile_files([str(src)])
    out = backend_emit_module("java").emit(ir)
    return "\n".join(out.values()) if isinstance(out, dict) else str(out)


def test_reference_spells_the_constructor_copy(tmp_path):
    out = _emit_java(CORPUS.read_text(encoding="utf-8"), tmp_path)
    assert 'return new Point(revlAdd(p.x, dx), p.y, "moved");' in out
    assert "return new Point(p.y, p.x, p.tag);" in out
    # the base is read, never assigned through
    assert "p.x =" not in out


def test_selfhost_emitter_is_byte_identical():
    import test_selfhost_emit_java as T
    ir = compile_files([str(CORPUS)])
    want = T._load_reference_emit().emit(ir)
    got = T._exec_emitted()["emit_java_src"](ir)
    assert got == want


def test_update_of_a_let_bound_base_uses_the_pinned_type(tmp_path):
    out = _emit_java(
        "type Point = { x: Int, y: Int }\n"
        "pub fn bump(p: Point) -> Point {\n"
        "  let q = p\n"
        "  return { q | x = q.x + 1 }\n"
        "}\n", tmp_path)
    assert "return new Point(revlAdd(q.x, 1L), q.y);" in out


@pytest.mark.skipif(JAVAC is None or JAVA is None, reason="no JDK on PATH")
def test_emitted_update_compiles_and_runs(tmp_path):
    out = _emit_java(CORPUS.read_text(encoding="utf-8"), tmp_path)
    pkg = out.splitlines()[0]  # `package revl;`
    assert pkg.startswith("package ")
    d = tmp_path / "src"
    (d / "revl").mkdir(parents=True)
    (d / "revl" / "Main.java").write_text(
        out.replace("package revl;", "package revl;", 1)
        + "\nclass Main {\n"
        "  public static void main(String[] args) {\n"
        "    Point p = new Point(1L, 2L, \"orig\");\n"
        "    Point m = move(p, 10L);\n"
        "    if (m.x != 11L || m.y != 2L || !m.tag.equals(\"moved\")) throw new RuntimeException(\"update fields wrong\");\n"
        "    if (p.x != 1L || p.y != 2L || !p.tag.equals(\"orig\")) throw new RuntimeException(\"base was mutated\");\n"
        "    Point s = swap_xy(p);\n"
        "    if (s.x != 2L || s.y != 1L || !s.tag.equals(\"orig\")) throw new RuntimeException(\"shared base\");\n"
        "  }\n"
        "}\n", encoding="utf-8")
    build = subprocess.run([JAVAC, "-d", str(tmp_path / "classes"),
                            str(d / "revl" / "Main.java")],
                           capture_output=True, text=True, timeout=300)
    assert build.returncode == 0, build.stderr
    run = subprocess.run([JAVA, "-cp", str(tmp_path / "classes"), "revl.Main"],
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr

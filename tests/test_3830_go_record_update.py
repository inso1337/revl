"""issue #3830 (go tier): functional record update `{r | f = e}` emits on go.

py/ts emit the update as a spread (`{**r, "f": e}` / `{...r, f: e}`); rust uses
struct-update syntax (`Foo { f: e, ..base }`). Go has neither, but a struct
value COPIES on assignment, so the go tier lowers the update to an IIFE:

    func() Point { _revl_upd := p; _revl_upd.X = ...; return _revl_upd }()

which is a fresh value with the named fields replaced — the base is untouched
and every update expression reads the same base, in order (docs/records.md
§2/§6). `backends/go/emit.py` (`_go_v3_expr`) and `selfhost/emit_go_core.rvl`
(`render_record_update`) emit the same bytes; the corpus document
tests/fixtures/emit_go_corpus/record_update.rvl is byte-compared by the CORPUS
sweep in test_selfhost_emit_go.py.

The stc (ir_version 1/2) component-world path keeps refusing it — those
documents carry no record types.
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

GO_BIN = shutil.which("go") or (
    "/usr/local/go/bin/go" if Path("/usr/local/go/bin/go").exists() else None)

CORPUS = ROOT / "tests" / "fixtures" / "emit_go_corpus" / "record_update.rvl"


def _emit_go(source: str, tmp_path: Path) -> str:
    src = tmp_path / "m.rvl"
    src.write_text(source, encoding="utf-8")
    ir = compile_files([str(src)])
    out = backend_emit_module("go").emit(ir)
    return "\n".join(out.values()) if isinstance(out, dict) else str(out)


def test_reference_spells_the_iife_update(tmp_path):
    out = _emit_go(CORPUS.read_text(encoding="utf-8"), tmp_path)
    assert ('return func() Point { _revl_upd := p; '
            '_revl_upd.X = revlAdd(p.X, dx); _revl_upd.Tag = "moved"; '
            'return _revl_upd }()') in out
    assert ('return func() Point { _revl_upd := p; '
            '_revl_upd.X = p.Y; _revl_upd.Y = p.X; return _revl_upd }()') in out
    # the base is read, never assigned through
    assert "_revl_upd := p;" in out and "p.X =" not in out


def test_selfhost_emitter_is_byte_identical():
    import test_selfhost_emit_go as T
    ir = compile_files([str(CORPUS)])
    want = T._load_reference_emit().emit(ir)
    got = T._exec_emitted()["emit_go_src"](ir)
    assert got == want


def _go_run(emitted: str, tmp_path: Path, name: str) -> None:
    if GO_BIN is None:
        pytest.skip("no Go toolchain on PATH")
    mod = tmp_path / name
    mod.mkdir(exist_ok=True)
    (mod / "go.mod").write_text("module emitted\n\ngo 1.25\n", encoding="utf-8")
    body = emitted.replace("package emitted", "package main", 1)
    (mod / "emitted.go").write_text(body, encoding="utf-8")
    (mod / "main.go").write_text(r'''package main

func main() {
	p := Point{X: 1, Y: 2, Tag: "orig"}
	m := move(p, 10)
	if m.X != 11 || m.Y != 2 || m.Tag != "moved" {
		panic("update fields wrong")
	}
	if p.X != 1 || p.Y != 2 || p.Tag != "orig" {
		panic("base was mutated")
	}
	s := swap_xy(p)
	if s.X != 2 || s.Y != 1 || s.Tag != "orig" {
		panic("both updates must read the same base")
	}
}
''', encoding="utf-8")
    proc = subprocess.run([GO_BIN, "run", "."], cwd=mod,
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, f"go run failed:\n{proc.stderr}\n{emitted}"


@pytest.mark.parametrize("backend", ["reference", "selfhost"])
def test_emitted_update_builds_and_runs(tmp_path, backend):
    import test_selfhost_emit_go as T
    ir = compile_files([str(CORPUS)])
    if backend == "reference":
        out = backend_emit_module("go").emit(ir)
        emitted = "\n".join(out.values()) if isinstance(out, dict) else str(out)
    else:
        emitted = T._exec_emitted()["emit_go_src"](ir)
    _go_run(emitted, tmp_path, f"mod_{backend}")

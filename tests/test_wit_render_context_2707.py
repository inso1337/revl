"""The worked example under examples/wit/ (issue #2707): a WIT resource whose
destructor is the revl undo.

`render_context.rvl` is the `revl import wit --backend py` output of
`render-context.wit`, byte for byte; `render_context_app.rvl` holds two
components that each acquire a render context with the destructor as the
undo. These tests pin that the import is current, that the app compiles, that
revl derives the release order (last acquired, first released, G7) and runs
it, that the undo cannot be dropped or swapped, and that the destructor cannot
be called anywhere else. The Rust crate under examples/wit/rust/ is the
reference implementation of the same WIT; its own order test runs here when
cargo is installed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files  # noqa: E402
from revl.export_wit import export_wit  # noqa: E402
from revl.import_wit import import_wit  # noqa: E402

EXAMPLE = ROOT / "examples" / "wit"
WIT = EXAMPLE / "render-context.wit"
IMPORTED = EXAMPLE / "render_context.rvl"
APP = EXAMPLE / "render_context_app.rvl"
# the path the committed import was generated from; it is in the header
WIT_ARG = "examples/wit/render-context.wit"


def _fresh_import() -> str:
    return import_wit(WIT.read_text(encoding="utf-8"), filename=WIT_ARG, backend="py")


def _compile(tmp_path: Path, imported: str, app: str) -> dict:
    a = tmp_path / "render_context.rvl"
    b = tmp_path / "render_context_app.rvl"
    a.write_text(imported, encoding="utf-8")
    b.write_text(app, encoding="utf-8")
    return compile_files([str(a), str(b)])


def _app() -> str:
    return APP.read_text(encoding="utf-8")


# ------------------------------------------------------------ the import

def test_the_committed_import_is_the_importer_output():
    """Drift: the example cannot rot when the importer changes."""
    assert IMPORTED.read_text(encoding="utf-8") == _fresh_import()


def test_the_destructor_is_the_bracket_release():
    source = _fresh_import()
    assert ("extern acquire fn render_context_new(width: Int, height: Int)"
            " -> RenderContext undo render_context_drop(result)") in source
    assert ("extern acquire fn render_context_drop(self: RenderContext) -> Unit"
            " undo render_context_settled()") in source
    assert "extern pure fn render_context_settled() -> Unit" in source


def test_the_acquiring_app_compiles_with_a_fresh_import(tmp_path):
    ir = _compile(tmp_path, _fresh_import(), _app())
    names = {c["name"] for c in ir["components"]}
    assert {"Painter", "Viewer"} <= names


def test_the_committed_files_compile_together():
    ir = compile_files([str(IMPORTED), str(APP)])
    assert "Canvas" in ir["services"]


def test_import_export_round_trip_is_stable(tmp_path):
    """The exported WIT is not byte-equal to the source (the exporter adds doc
    comments and markers), so the check is the IR shape, as in
    tests/test_export_wit.py."""
    ir1 = compile_files([str(IMPORTED)])
    wit = export_wit(ir1, service="Render")
    assert "resource render-context {" in wit
    back = tmp_path / "back.rvl"
    back.write_text(import_wit(wit, filename="round.wit"), encoding="utf-8")
    ir2 = compile_files([str(back)])

    def shape(ir):     # the doc lines name the source file, so leave them out
        return {name: (m["params"], m.get("returns"), m.get("emission"))
                for name, m in ir["services"]["Render"]["methods"].items()}
    assert shape(ir1) == shape(ir2)
    assert shape(ir1)["render_context_draw"][2] is True
    assert shape(ir1)["render_context_size"][2] is False

    def resources(ir):     # the destructor is an acquire too, returning Unit
        return {e["returns"] for e in ir["externs"]
                if e.get("class") == "acquire" and e.get("returns") != "Unit"}
    assert resources(ir1) == resources(ir2) == {"RenderContext"}


# ------------------------------------------------------ the release order

def test_the_derived_release_order_is_last_acquired_first(tmp_path):
    """G7: teardown is derived, not written. Viewer requires Painter, so it
    loads after it and is released before it."""
    ir = _compile(tmp_path, _fresh_import(), _app())
    order = ir["manifest"]["loadOrder"]
    assert order.index("Painter") < order.index("Viewer")
    teardown = list(reversed(order))
    assert teardown.index("Viewer") < teardown.index("Painter")


def test_removing_the_undo_is_refused(tmp_path):
    app = _app().replace(
        'effect render_context_new(320, 240) undo render_context_drop(ctx)',
        'effect render_context_new(320, 240)')
    assert app != _app()
    with pytest.raises(RevlError, match="effect has no site `undo`"):
        _compile(tmp_path, _fresh_import(), app)


def test_an_undo_that_is_not_the_declared_inverse_is_refused(tmp_path):
    app = _app().replace(
        'effect render_context_new(320, 240) undo render_context_drop(ctx)',
        'effect render_context_new(320, 240) undo render_context_settled()')
    assert app != _app()
    with pytest.raises(RevlError, match=r"write `undo render_context_drop\(ctx\)`"):
        _compile(tmp_path, _fresh_import(), app)


def test_the_destructor_cannot_be_called_from_a_plain_fn(tmp_path):
    leak = "\nfn leak(ctx: RenderContext) -> Unit = render_context_drop(ctx)\n"
    with pytest.raises(RevlError, match="cannot be called in the body of fn `leak`"):
        _compile(tmp_path, _fresh_import(), _app() + leak)


# --------------------------------------------------- the runtime round trip

_NEW_STUB = "  = @py { # construct the WIT resource render-context here }"
_DROP_STUB = "  = @py { # drop the WIT resource render-context here }"
_NEW_BODY = ('  = @py { import os; open(os.environ["RC_LOG"], "a")'
             '.write(f"new {width}\\n"); return {"handle": width} }')
_DROP_BODY = ('  = @py { import os; open(os.environ["RC_LOG"], "a")'
              '.write(f"drop {self[\'handle\']}\\n"); return None }')
_LIFECYCLE = '''
lifecycle test "each render context is released by its own undo, last first" {
  load Painter
  load Viewer
  abort
  assert no_residue
}
'''


def _has_cordis() -> bool:
    import importlib.util
    return importlib.util.find_spec("cordis") is not None


@pytest.mark.skipif(not _has_cordis(), reason="drives a live cordis-py composition; "
                    "install it with `sh backends/python/setup.sh`")
def test_the_runtime_runs_the_destructor_as_the_undo_last_first(tmp_path):
    """A copy of the import with recording bodies in place of the two stubs
    (same signatures), compiled with the app: the runtime calls each
    destructor once, in the derived order, and leaves no residue."""
    imported = _fresh_import()
    assert _NEW_STUB in imported and _DROP_STUB in imported
    recording = imported.replace(_NEW_STUB, _NEW_BODY).replace(_DROP_STUB, _DROP_BODY)
    path = tmp_path / "render_context_run.rvl"
    path.write_text(recording + "\n" + _app() + _LIFECYCLE, encoding="utf-8")
    log = tmp_path / "events.txt"
    env = dict(os.environ, RC_LOG=str(log))
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run([sys.executable, "-m", "revl", "test", str(path)],
                            cwd=ROOT, env=env, capture_output=True, text=True,
                            timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[py] pass: 1 test(s) passed" in result.stdout
    assert log.read_text(encoding="utf-8").splitlines() == [
        "new 640", "new 320", "drop 320", "drop 640"]


# ------------------------------------------------------------ the Rust side

@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is not installed")
def test_the_rust_reference_drops_last_first(tmp_path):
    env = dict(os.environ, CARGO_TARGET_DIR=str(tmp_path / "target"))
    result = subprocess.run(
        ["cargo", "test", "--offline", "-q", "--manifest-path",
         str(EXAMPLE / "rust" / "Cargo.toml")],
        env=env, capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout

"""issue #3821: a ts lifecycle test that ends with a component still loaded now
runs that component's undo, passed or failed.

The py driver wraps the test body in `try:` with a `finally:` that disposes
every live fiber in reverse load order (`backends/python/emit.py`
`_emit_lifecycle_test`), so an `assert` that fails before its `unload` still
releases what the component acquired. The ts driver emitted the steps bare
inside `_revl_test_context(async () => { ... })`, so the undo ran only for an
explicit `unload` and a failing (or passing, un-unloaded) test leaked the
component's resources on ts.

The ts driver now emits the same shape: the preamble (context, baseline, fiber
map) stays at driver depth, the steps run inside `try { ... }`, and a
`finally` disposes `Array.from($revl_fibers.values()).reverse()` with a
per-fiber `try/catch`, then clears the map. `selfhost/emit_ts.rvl`'s
`lifecycle_test_lines` mirrors it byte-for-byte (the CORPUS sweep in
test_selfhost_emit_ts.py covers lifecycle_abort.rvl and host_map_journal.rvl).

The runnable half: the issue's repro (an `extern acquire ... undo release`
writing a marker file) is run under `--backend py` here; the marker is gone
after both a failing and a passing no-`unload` test. The ts run needs vitest
in backends/typescript and skips without it, exactly like
tests/test_3053_lifecycle_driver_runtime_names.py.
"""

import os
import shutil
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

REPRO = """extern acquire fn hold(path: Str) -> Handle undo release(result)
= @py {
    open(path, "w").close()
    return path
  }
= @ts {
    const fs = process.getBuiltinModule("node:fs");
    fs.writeFileSync(path, "");
    return path;
  }

extern pure fn release(h: Handle)
= @py {
    import os
    os.remove(h)
  }
= @ts {
    const fs = process.getBuiltinModule("node:fs");
    fs.rmSync(h, { force: true });
  }

service Probe { fn ping() -> Int }

component Holder provides p: Probe {
  let h = effect hold("MARKER") undo release(h)
  provide p {
    fn ping() = 1
  }
}

lifecycle test "failing assert after load" {
  load Holder
  let n = call p.ping()
  assert n == 2
}

lifecycle test "passing assert, no unload" {
  load Holder
  let n = call p.ping()
  assert n == 1
}
"""


def _ts_source(source: str) -> str:
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "t.rvl"
        p.write_text(source, encoding="utf-8")
        return backend_emitter("typescript").emit(compile_files([str(p)]))


def test_ts_driver_wraps_steps_in_try_finally_with_reverse_dispose():
    src = _ts_source(REPRO.replace("MARKER", "/tmp/marker.flag"))
    assert "    try {" in src
    finally_at = src.index("    } finally {")
    try_at = src.index("    try {")
    assert try_at < finally_at
    # the steps (load/call/assert) sit INSIDE the try
    assert src.index("$revl_plug($revl_root, Holder") > try_at
    assert src.index('expect(revlEq($revl_l, $revl_r)') > try_at
    assert src.index("    } finally {") < src.index(
        "for (const $revl_f of Array.from($revl_fibers.values()).reverse()) {")
    assert "try { await $revl_f.dispose() } catch {}" in src
    assert "$revl_fibers.clear()" in src


def test_ts_selfhost_emitter_is_byte_identical():
    import test_selfhost_emit_ts as T
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "t.rvl"
        p.write_text(REPRO.replace("MARKER", "/tmp/marker.flag"), encoding="utf-8")
        ir = compile_files([str(p)])
    want = T._load_reference_emit().emit(ir)
    got = T._exec_emitted()["emit_ts_src"](ir)
    assert got == want


def _revl_test(*args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-m", "revl", "test", *args],
                          cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=900)


@pytest.mark.parametrize("backend", ["py", "ts"])
def test_undo_runs_at_test_end_on_every_tier(backend, tmp_path):
    if backend == "ts" and (shutil.which("node") is None or not (
            ROOT / "backends" / "typescript" / "node_modules" / ".bin" / "vitest"
    ).exists()):
        pytest.skip("vitest is not installed in backends/typescript")
    marker = tmp_path / "marker.flag"
    src = REPRO.replace("MARKER", str(marker))
    path = tmp_path / "t.rvl"
    path.write_text(src, encoding="utf-8")
    result = _revl_test("--backend", backend, str(path))
    # the failing-assert test must fail, the passing one pass; either way the
    # undo ran and the marker file is gone
    assert marker.exists() is False, (
        f"marker leaked after {backend} run:\n{result.stdout}\n{result.stderr}")
    if backend == "py":
        assert result.returncode != 0  # one lifecycle test fails its assert
        assert "failing assert after load" in result.stdout

"""issue #3821: when a ts lifecycle test ends with a component still loaded,
that component's undo runs, whether the test passed or an assert failed.

The py driver runs a lifecycle test's steps inside `try:` and its `finally:`
disposes every live fiber in reverse load order, swallowing an undo that
raises so the earlier-loaded components are still torn down. The ts driver
emitted the steps bare, so the undo ran only on an explicit `unload` and a
test that ended loaded (the usual way a test fails) leaked what the component
acquired. The ts driver (and its selfhost mirror) now has the same
`try { ... } finally { ... }` teardown.

The end-to-end cases run the issue's program on both tiers and check that the
marker file written by the acquire is gone afterwards. Each tier skips when
its runtime is not installed (cordis-py for py, vitest for ts), never
vacuously: a run whose output says it skipped is a pytest skip, not a pass.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from revl import compile_files  # noqa: E402
from revl.test import required_tiers  # noqa: E402
from _backend_import import backend_emitter  # noqa: E402

EXTERNS = """extern acquire fn hold(path: Str) -> Handle undo release(result)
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

extern acquire fn grab(n: Str) -> Token undo drop(result)
= @py {
    return n
  }
= @ts {
    return n;
  }

extern pure fn drop(n: Token)
= @py {
    raise RuntimeError("undo failed")
  }
= @ts {
    throw new Error("undo failed");
  }

service Probe { fn ping() -> Int }
service Other { fn pong() -> Int }

component Holder provides p: Probe {
  let h = effect hold("MARKER") undo release(h)
  provide p {
    fn ping() = 1
  }
}

component Breaker provides o: Other {
  let g = effect grab("x") undo drop(g)
  provide o {
    fn pong() = 2
  }
}
"""

# case -> (test body, the run passes)
CASES = {
    # the issue's program: an assert fails while Holder is still loaded
    "failing_assert": ("load Holder\n  let n = call p.ping()\n  assert n == 2", False),
    # the test passes but never unloads
    "passing_no_unload": ("load Holder\n  let n = call p.ping()\n  assert n == 1", True),
    # Breaker (loaded last, torn down first) has an undo that throws; as on
    # py, that is swallowed and Holder is still torn down
    "undo_throws": ("load Holder\n  load Breaker\n  let n = call p.ping()\n  assert n == 1", True),
    # an explicit unload, then a failing assert: the undo runs once, at unload
    "unload_then_fail": ("load Holder\n  let n = call p.ping()\n  unload Holder\n  assert n == 2", False),
}


def _program(case: str, marker: str) -> str:
    body, _ = CASES[case]
    return (EXTERNS.replace("MARKER", marker)
            + '\nlifecycle test "t" {\n  ' + body + "\n}\n")


def _ts_source(source: str) -> str:
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "t.rvl"
        p.write_text(source, encoding="utf-8")
        return backend_emitter("typescript").emit(compile_files([str(p)]))


def test_ts_driver_steps_sit_in_try_with_reverse_dispose_finally():
    src = _ts_source(_program("failing_assert", "/tmp/never-written.flag"))
    try_at = src.index("    try {")
    finally_at = src.index("    } finally {")
    assert try_at < src.index("$revl_plug($revl_root, Holder") < finally_at
    assert try_at < src.index("expect(revlEq($revl_l, $revl_r)") < finally_at
    loop_at = src.index(
        "for (const $revl_f of Array.from($revl_fibers.values()).reverse()) {")
    assert finally_at < loop_at
    assert "try { await $revl_f.dispose() } catch {}" in src[loop_at:]


def test_ts_selfhost_emitter_is_byte_identical():
    import test_selfhost_emit_ts as T
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "t.rvl"
        p.write_text(_program("undo_throws", "/tmp/never-written.flag"),
                     encoding="utf-8")
        ir = compile_files([str(p)])
    assert T._exec_emitted()["emit_ts_src"](ir) == T._load_reference_emit().emit(ir)


def _ts_runtime_missing() -> bool:
    return shutil.which("node") is None or not (
        ROOT / "backends" / "typescript" / "node_modules" / ".bin" / "vitest").exists()


@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.parametrize("backend", ["py", "ts"])
def test_undo_runs_when_the_test_ends_loaded(backend, case, tmp_path):
    def skip(why: str) -> None:
        # a tier REVL_REQUIRE_TIERS names must really run: fail, never skip
        if backend in required_tiers():
            pytest.fail(f"{backend} is a required tier but {why}")
        pytest.skip(why)

    if backend == "ts" and _ts_runtime_missing():
        skip("vitest is not installed in backends/typescript")
    marker = tmp_path / "marker.flag"
    path = tmp_path / "t.rvl"
    path.write_text(_program(case, str(marker)), encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-m", "revl", "test", "--backend", backend, str(path)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)
    out = result.stdout + result.stderr
    if f"[{backend}] skip:" in out:
        skip(f"the {backend} runtime is not installed")
    passes = CASES[case][1]
    assert (result.returncode == 0) == passes, out[-2000:]
    if not passes:
        # the run failed on the test's own assert, not on a compile error or
        # a missing-tier failure
        assert "assert n == 2" in out, out[-2000:]
    assert not marker.exists(), f"undo did not run on {backend}:\n{out[-2000:]}"

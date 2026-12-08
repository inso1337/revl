"""Issue #3968 on the ts tier: `let t = start <call>` and its `Task[T]` handle.

The emission shape is checked without a toolchain; the behaviour (two started
calls overlap, `result()` walks its states, `cancel()` stops a task, disposing
the component cancels the running ones and reports them, a failure nobody
read is residue) runs the emitted module under the plain-node tier runner,
the same bytes `revl run --backend ts` executes. The documents are the ones
tests/test_3968_task_start.py runs on the py reference tier, so the two tiers
are held to one behaviour.

Lives here for the reason test_lifecycle_async_isolation.py gives: the
`backend-typescript` CI job runs `pytest backends/typescript/` on a checkout
that has just done `npm ci`, so node and cordis are present there.

Every test fails on the base tree, where the syntax is refused.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))
if str(_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(_ROOT / "tests"))

from revl import compile_source                             # noqa: E402
from revl.test import _node_can_run_emitted, _node_version   # noqa: E402
from test_3968_task_start import (                          # noqa: E402
    _FAIL_READ, _FAIL_UNREAD, _ISSUE_PROBE, _LIFECYCLE)

_RUNNER = _HERE / "scripts" / "node-tier-runner.mjs"
_GENERATED = _HERE / "tests" / "generated"

needs_toolchain = pytest.mark.skipif(
    not (_HERE / "node_modules" / "cordis").exists()
    or not _node_can_run_emitted(_node_version()),
    reason="needs backends/typescript/node_modules and node >= 22.18 "
           "(`cd backends/typescript && npm ci`)",
)

# Appended to the emitted module: once every case ran, print the host trace
# so the test can read what the runtime reported (the py twin reads the same
# trace through `runtime.add_trace`).
_TRACE_DUMP = """
const $revl_trace = await import("../../runtime.ts")
process.on("exit", () => {
  for (const line of $revl_trace.hostLog) console.log("TRACE " + line)
})
"""


def _emitter():
    spec = importlib.util.spec_from_file_location("revl_ts_emit_3968", _HERE / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _emit(source: str, filename: str) -> str:
    return _emitter().emit(compile_source(source, filename),
                           runtime_import="../../runtime.ts")


def _run(source: str, filename: str) -> tuple[int, str]:
    _GENERATED.mkdir(parents=True, exist_ok=True)
    # not a `.test.ts`: the tier runner drives it, and vitest's include glob
    # must not collect it into the backend's own suite
    path = _GENERATED / f"task_start_3968_{Path(filename).stem}.ts"
    path.write_text(_emit(source, filename) + _TRACE_DUMP, encoding="utf-8")
    try:
        result = subprocess.run(["node", str(_RUNNER), str(path)], cwd=_HERE,
                                capture_output=True, text=True, timeout=300)
    finally:
        path.unlink(missing_ok=True)
    return result.returncode, result.stdout + result.stderr


def test_the_emission_hands_the_call_to_the_frame():
    text = _emit(_ISSUE_PROBE + _LIFECYCLE, "probe.rvl")
    # the started call renders without an await seed, inside `Frame.start`
    assert '$revl_frame.start(ctx.w.long("a"), "w.long")' in text
    assert '$revl_frame.start(ctx.w.short("b"), "w.short")' in text
    assert "await ctx.w.long" not in text
    # the handle's verbs, and `await` of the handle
    assert "(a).done()" in text and "(a).result()" in text and "(t).cancel()" in text
    assert "await a\n" in text
    # the component carries a frame because a method starts a task
    assert "const $revl_frame = new" in text or "$revl_frame = new" in text


@needs_toolchain
def test_overlap_states_cancel_and_dispose_run_under_node():
    code, out = _run(_ISSUE_PROBE + _LIFECYCLE, "probe.rvl")
    assert code == 0, out
    assert "4 emitted test(s) passed" in out, out
    assert "TRACE task w.long start" in out
    assert "TRACE task w.short done" in out
    # cancel: the handle settled as cancelled (a Promise cannot be
    # interrupted, so the worker's own job still runs out; its value is dropped)
    assert "TRACE task w.long cancelled" in out
    # the cancelled handle never reports done: the runtime drops what the
    # worker's own job later settles to
    cancelled_at = out.index("TRACE task w.long cancelled")
    assert "TRACE task w.long done" not in out[cancelled_at:]
    # dispose: the task `leave()` left running was cancelled on unload
    assert "TRACE task hang cancelled on unload" in out


@needs_toolchain
def test_a_failure_read_through_result_is_some_err():
    code, out = _run(_FAIL_READ, "fail_read.rvl")
    assert code == 0, out
    assert "1 emitted test(s) passed" in out, out
    assert "TRACE task explode failed: " in out and "boom x" in out
    assert "failed unread" not in out


@needs_toolchain
def test_a_failure_nobody_read_is_reported_as_residue():
    code, out = _run(_FAIL_UNREAD, "fail_unread.rvl")
    assert code != 0, out
    assert "TRACE task explode failed unread: " in out and "boom y" in out
    # `assert no_residue` sees it through the runtime snapshot
    assert "residue detected (R4)" in out
    assert '"taskResidue"' in out and "H.explode" in out


def test_an_async_argument_of_a_started_call_keeps_its_await_seed():
    """Only the started call's own seed stays out: `w.get("k")` in its
    argument is awaited by the body before `Frame.start` receives the
    Promise (the first cut dropped every seed under the start)."""
    from test_3968_task_start import _ASYNC_ARGUMENT  # noqa: PLC0415
    src = _ASYNC_ARGUMENT + """
service Host { async fn tock() -> Bool }
component H requires w: Worker provides h: Host {
  provide h { async fn tock() { let a = start w.long(w.get("k"))  await a  return a.done() } }
}
"""
    text = _emit(src, "arg.rvl")
    assert '$revl_frame.start(ctx.w.long((await ctx.w.get("k"))), "w.long")' in text

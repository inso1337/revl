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
    _AMBIENT, _CANCEL_CLEANUP, _CANCEL_STATES, _CHURN, _CONCURRENT,
    _FAIL_READ, _FAIL_UNREAD, _FAILED, _ISSUE_PROBE, _LIFECYCLE,
    _SAME_METHOD, _SWAP, _TIMER, _UNLOAD_ORDER)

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
const $revl_fs = await import("node:fs")
process.on("exit", () => {
  // synchronous writes: a piped `console.log` is cut short at exit
  const out = Buffer.from($revl_trace.hostLog.map((line) => "TRACE " + line + "\\n").join(""))
  for (let at = 0; at < out.length;) {
    try { at += $revl_fs.writeSync(1, out, at) } catch { /* pipe full: retry */ }
  }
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
    assert '$revl_frame.start(() => ctx.w.long("a"), "w.long")' in text
    assert '$revl_frame.start(() => ctx.w.short("b"), "w.short")' in text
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
    assert ('(($revl_a0: any) => $revl_frame.start(() => ctx.w.long($revl_a0), '
            '"w.long"))((await ctx.w.get("k")))') in text


# -- the host loop (the documents of tests/test_3968_task_start.py) -----------


def _green(src: str, name: str) -> str:
    code, out = _run(src, name)
    assert code == 0, out
    assert "1 emitted test(s) passed" in out, out
    return out


@needs_toolchain
def test_started_turns_run_at_once_while_the_component_serves_calls():
    _green(_CONCURRENT, "concurrent.rvl")


@needs_toolchain
def test_cancel_on_a_running_a_cancelled_and_a_finished_task():
    out = _green(_CANCEL_STATES, "states.rvl")
    assert out.count("TRACE task child cancelled") == 1, out


@needs_toolchain
def test_a_failed_task_leaves_the_component_and_the_others_running():
    out = _green(_FAILED, "failed.rvl")
    assert "TRACE task explode failed: " in out and "boom x" in out
    assert "failed unread" not in out


@needs_toolchain
def test_a_ticks_task_outlives_the_tick_and_the_timer():
    out = _green(_TIMER, "timer.rvl")
    assert "cancelled" not in out, out


@needs_toolchain
def test_swapping_the_component_cancels_its_running_task():
    # a Promise cannot be interrupted: the cancelled call has not cleaned up
    out = _green(_SWAP.replace("CLEANED", "0"), "swap.rvl")
    assert "TRACE task child cancelled on unload" in out


@needs_toolchain
def test_cancel_cleans_up_one_task_and_drops_the_threads_result():
    # ts runs the host's `finally` only when the call ends by itself
    _green(_CANCEL_CLEANUP.replace("CLEANED", "0"), "cleanup.rvl")


@needs_toolchain
def test_each_task_keeps_its_own_current_turn():
    _green(_AMBIENT, "ambient.rvl")


@needs_toolchain
def test_three_thousand_tasks_from_one_activation():
    out = _green(_CHURN, "churn.rvl")
    assert out.count("TRACE task quick done") == 3000


@needs_toolchain
def test_two_started_calls_of_one_method_run_side_by_side():
    # a Promise cannot be interrupted: the cancelled turn goes on once its
    # host call returns, and runs what follows the await
    _green(_SAME_METHOD.replace("WENT_ON", "1"), "same.rvl")


@needs_toolchain
def test_unload_cancels_the_tasks_before_it_drops_the_components_map():
    out = _green(_UNLOAD_ORDER, "order.rvl")
    cancelled = out.index("TRACE task child cancelled on unload")
    assert cancelled < out.index("TRACE map#1.drop"), out


def test_a_started_calls_arguments_are_evaluated_by_the_body():
    """A fault in an argument is the body's, as on py, not the task's."""
    src = _LIFECYCLE_ARGS
    text = _emit(src, "args.rvl")
    assert ('(($revl_a0: any) => $revl_frame.start(() => ctx.w.long($revl_a0), '
            '"w.long"))(') in text
    assert "start(() => ctx.w.long(\"a" not in text


def test_a_handle_parameter_is_typed_as_the_runtime_handle():
    text = _emit(_LIFECYCLE_ARGS + "fn ready(t: Task[Str]) -> Bool = t.done()\n",
                 "typed.rvl")
    assert "t: RevlTask<string>" in text
    assert "type RevlTask" in text


_LIFECYCLE_ARGS = """
service Worker { async fn long(name: Str) -> Str }
component W provides w: Worker { provide w { async fn long(name) { await Job.run(name)  return name } } }
service Host { async fn tick(n: Int) -> Bool }
component H requires w: Worker provides h: Host {
  provide h { async fn tick(n) { let t = start w.long(`a${7.div_trunc(n)}`)  await t  return t.done() } }
}
"""


_LATE = """
let made = 0
const late = () => { made += 1; return forever() }
if (STARTED) await frame.start(one, "first")
for (const dispose of disposers) dispose()
frame.drain()
const task = frame.start(late, "late")
await turn()
check(task.done() && made === 0, "never made")
check(frame.trackedTasks().length === 0, "not tracked")
check(hostLog.includes("task late cancelled on unload"), "recorded")
"""


@needs_toolchain
@pytest.mark.parametrize("started_before", ["true", "false"])
def test_nothing_starts_after_the_activation_is_torn_down(started_before):
    _run_frame(_LATE.replace("STARTED", started_before), f"late_{started_before}")


_FRAME_SCRIPT = """
import { Frame, hostLog } from "../../runtime.ts"

const disposers: Array<() => void> = []
const ctx: any = { effect: (setup: () => () => void) => { disposers.push(setup()) } }
const frame = new Frame(ctx, "H")
const forever = () => new Promise<number>(() => {})
const one = () => Promise.resolve(1)
const turn = () => new Promise((done) => setTimeout(done, 0))
const check = (ok: boolean, what: string) => { if (!ok) throw new Error(what) }

SCENARIO
console.log("OK")
"""

_LEAK = """
for (let i = 0; i < 2000; i++) await frame.start(one, "ok")
const unawaited = Array.from({ length: 2000 }, () => frame.start(one, "ok"))
const cancelled = Array.from({ length: 2000 }, () => frame.start(forever, "forever"))
for (const task of cancelled) task.cancel()
const unread = frame.start(() => Promise.reject(new Error("no")), "bad")
const running = frame.start(forever, "forever")
await turn()
check(unawaited.every((task) => task.done()), "settled")
let held = frame.trackedTasks()
check(held.length === 2 && held[0] === unread && held[1] === running, `held ${held.length}`)
unread.result()
check(frame.trackedTasks().length === 1, "a read failure is released")
running.cancel()
check(frame.trackedTasks().length === 0, "nothing left")
"""

_ABORT = """
const task = frame.start(forever, "forever")
frame.abort()
for (const dispose of disposers) dispose()
check(task.done(), "cancelled")
check(hostLog.includes("task forever cancelled on unload"), "recorded")
"""


def _run_frame(scenario: str, name: str) -> None:
    _GENERATED.mkdir(parents=True, exist_ok=True)
    path = _GENERATED / f"task_start_3968_{name}.ts"
    path.write_text(_FRAME_SCRIPT.replace("SCENARIO", scenario), encoding="utf-8")
    try:
        result = subprocess.run(["node", str(path)], cwd=_HERE,
                                capture_output=True, text=True, timeout=300)
    finally:
        path.unlink(missing_ok=True)
    assert result.returncode == 0 and "OK" in result.stdout, \
        result.stdout + result.stderr


@needs_toolchain
def test_settled_tasks_leave_the_frame():
    _run_frame(_LEAK, "leak")


@needs_toolchain
def test_an_abort_cancels_the_running_tasks_and_records_it():
    _run_frame(_ABORT, "abort")


@needs_toolchain
@pytest.mark.parametrize("keys, remove, entries", [
    (["a", "b", "c", "d"], False, 4),
    (["a", "b", "c", "d"], True, 8),  # removing releases nothing
    (["a", "a", "a", "a"], True, 8),
    (["a", "a", "a", "a"], False, 4),  # no coalescing on ts
])
def test_teardown_entries_a_stored_handle_keeps(keys, remove, entries):
    """Counted as the undos that run at unload."""
    from test_3968_task_start import _kept  # noqa: PLC0415
    text = _emit(_kept(keys, remove), "kept.rvl")
    for undo in ("tasks.remove(k)", "tasks.insert(k, prev)"):
        seam = f"guard(() => {undo})"
        assert text.count(seam) == 1, text
        text = text.replace(
            seam, f"guard(() => {{ console.log('UNDO'); return {undo} }})")
    _GENERATED.mkdir(parents=True, exist_ok=True)
    path = _GENERATED / "task_start_3968_kept.ts"
    path.write_text(text, encoding="utf-8")
    try:
        result = subprocess.run(["node", str(_RUNNER), str(path)], cwd=_HERE,
                                capture_output=True, text=True, timeout=300)
    finally:
        path.unlink(missing_ok=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("UNDO\n") == entries, result.stdout

"""Checked parallel emissions on the ts tier (item 259, slice 3).

The py tier fans a checked group out (backends/python/tests/
test_parallel_259_runtime.py); these tests hold the ts port to the same rules:
only idempotent members with idempotent-or-absent compensation fan out, each
branch records into its own sink replayed in plan order, every branch is
driven to completion, compensations register in plan order, and the first
fault is raised at the join.

The emission shape is checked without a toolchain; the behaviour runs the
emitted module under the plain-node tier runner (see test_task_start_ts.py).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from revl import compile_source                             # noqa: E402
from revl.test import _node_can_run_emitted, _node_version   # noqa: E402

_RUNNER = _HERE / "scripts" / "node-tier-runner.mjs"
_GENERATED = _HERE / "tests" / "generated"

needs_toolchain = pytest.mark.skipif(
    not (_HERE / "node_modules" / "cordis").exists()
    or not _node_can_run_emitted(_node_version()),
    reason="needs backends/typescript/node_modules and node >= 22.18 "
           "(`cd backends/typescript && npm ci`)",
)

# Printed at exit: the host trace and the time each branch started.
_TRACE_DUMP = """
const $revl_trace = await import("../../runtime.ts")
const $revl_fs = await import("node:fs")
process.on("exit", () => {
  const g = (globalThis as any).__revl259 ?? { starts: [] }
  const lines = $revl_trace.hostLog.map((line) => "TRACE " + line + "\\n").join("")
    + "STARTS " + JSON.stringify(g.starts) + "\\n"
  const out = Buffer.from(lines)
  for (let at = 0; at < out.length;) {
    try { at += $revl_fs.writeSync(1, out, at) } catch { /* pipe full: retry */ }
  }
})
"""

_FIRE = (
    '@ts {{\n'
    '  const g = ((globalThis as any).__revl259 ??= {{ starts: [] }})\n'
    '  g.starts.push(Date.now())\n'
    '  record("fire " + x)\n'
    '  await new Promise((done) => setTimeout(done, 50))\n'
    '{fail}'
    '  return x\n'
    '}}'
)


def _source(kw: str, *, fault: bool = False) -> str:
    """Three distinct-capability awaited emissions of 50 ms each, every one
    with a compensation. `kw` toggles `idempotent`, so the same body compiles
    fanned out (`idempotent `) or sequential (``), the baseline."""
    out = []
    for tag, cap in (("a", "send.email"), ("b", "db.write"), ("c", "metrics")):
        fail = ("  throw new Error(\"boom \" + x)\n"
                if fault and tag == "b" else "")
        out.append(f"extern emission[{cap}] {kw}async fn fire_{tag}(x: Str) -> Str\n"
                   f"  = {_FIRE.format(fail=fail)}\n")
        out.append(f"extern emission[{cap}] {kw}fn undo_{tag}(x: Str) -> Str\n"
                   f'  = @ts {{ record("comp " + x); return x }}\n')
    out.append(
        "component W {\n"
        '  await emit fire_a("a") compensate undo_a("a")\n'
        '  await emit fire_b("b") compensate undo_b("b")\n'
        '  await emit fire_c("c") compensate undo_c("c")\n'
        "}\n"
        'lifecycle test "three emissions" {\n'
        "  load W\n"
        "  unload W\n"
        "}\n")
    return "".join(out)


def _emitter():
    spec = importlib.util.spec_from_file_location("revl_ts_emit_259", _HERE / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _emit(source: str) -> str:
    return _emitter().emit(compile_source(source, "p259.rvl"),
                           runtime_import="../../runtime.ts")


def _run(source: str, stem: str) -> tuple[int, str]:
    _GENERATED.mkdir(parents=True, exist_ok=True)
    path = _GENERATED / f"parallel_259_{stem}.ts"
    path.write_text(_emit(source) + _TRACE_DUMP, encoding="utf-8")
    try:
        result = subprocess.run(["node", str(_RUNNER), str(path)], cwd=_HERE,
                                capture_output=True, text=True, timeout=300)
    finally:
        path.unlink(missing_ok=True)
    return result.returncode, result.stdout + result.stderr


def _trace(out: str) -> list[str]:
    return [line[len("TRACE "):] for line in out.splitlines()
            if line.startswith("TRACE ") and (" a" in line or " b" in line
                                               or " c" in line)]


def _starts(out: str) -> list[int]:
    line = next(l for l in out.splitlines() if l.startswith("STARTS "))
    return json.loads(line[len("STARTS "):])


# -- the emitted shape ----------------------------------------------------------


def test_an_idempotent_group_fans_out_and_a_non_idempotent_one_does_not():
    par = _emit(_source("idempotent "))
    assert "await revlParallel([" in par
    block = par[par.index("await revlParallel(["):]
    block = block[:block.index("\n      ])")]
    assert block.count("async () => ") == 3, block
    assert "revlRaiseFirst(" in par
    # plan-order join: flush, then the compensation of a branch that fired
    assert par.index("revlFlush($revl_group") < par.index("].ok) {")
    seq = _emit(_source(""))
    assert "revlParallel" not in seq


def test_a_non_idempotent_compensation_keeps_the_group_sequential():
    src = _source("idempotent ").replace(
        "extern emission[db.write] idempotent fn undo_b",
        "extern emission[db.write] fn undo_b")
    assert "revlParallel" not in _emit(src)


def test_a_single_emission_emits_no_fan_out():
    src = ("extern emission[send.email] idempotent async fn fire(x: Str) -> Str"
           " = @ts { return x }\n"
           'component W {\n  await emit fire("a")\n}\n')
    assert "revlParallel" not in _emit(src)


# -- under node -------------------------------------------------------------------


@needs_toolchain
def test_three_50ms_emissions_overlap_and_trace_like_py():
    code, out = _run(_source("idempotent "), "par")
    assert code == 0, out
    starts = _starts(out)
    assert len(starts) == 3, out
    # concurrent: all three started before the first 50 ms wait ended
    assert max(starts) - min(starts) < 40, starts
    # the py tier's trace for the same body (test_parallel_259_runtime.py)
    assert _trace(out) == ["fire a", "fire b", "fire c"], out

    code, seq_out = _run(_source(""), "seq")
    assert code == 0, seq_out
    seq_starts = _starts(seq_out)
    assert max(seq_starts) - min(seq_starts) >= 90, seq_starts
    assert _trace(seq_out) == _trace(out)


@needs_toolchain
def test_a_faulting_second_branch_completes_the_others_and_raises_once():
    code, out = _run(_source("idempotent ", fault=True), "fault")
    trace = _trace(out)
    # every branch ran to completion before the join
    assert trace[:3] == ["fire a", "fire b", "fire c"], out
    # a and c registered in plan order, so teardown runs them newest first;
    # b faulted and registered nothing
    assert trace[3:] == ["comp c", "comp a"], out
    assert out.count("boom b") == 1, out

"""Issue #3445: a host body that installs a process signal handler is restored
at teardown, and the residue proof reports the leftover.

A host body of an extern can call `signal.signal` — process-wide state that
outlives the component's `undo` and replaces whatever the runtime installed
for its own teardown. Nothing restored it, and the residue proof still
printed "left nothing behind".

What holds now: the driver snapshots the process signal handlers at boot
(inside the loop, before any host body runs, so handlers the runtime's own
scaffolding installs — asyncio.run's SIGINT, the watch loop's — are part of
the baseline), and at teardown every handler that differs from that baseline
is reported as residue, naming the signal, and restored to its boot handler.

Checked here:
  * a real `python -m revl run --once` subprocess whose `acquire` body
    installs SIGTERM and SIGINT handlers: teardown prints the FAIL naming
    both signals and "RESIDUE LEFT", not "no residue" (fails on base);
  * the same composition driven in-process: after `hold_repl(once=True)`
    returns, `signal.getsignal` reads the pre-run handler again, i.e. the
    restore is real, not just reported (fails on base);
  * a composition whose host body touches no signal still reports
    "process signal handlers back to baseline" and "no residue".
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

pytestmark = [
    pytest.mark.skipif(importlib.util.find_spec("cordis") is None,
                       reason="the py tier needs the cordis-py runtime (backends/python/setup.sh)"),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

#: the issue's repro: the `acquire` body installs SIGTERM and SIGINT handlers
#: and the `undo` body does not restore them.
GRAB = """extern acquire fn grab(name: Str) -> Mark undo release(result) = @py {
    import signal
    def h(signum, frame):
        pass
    signal.signal(signal.SIGTERM, h)
    signal.signal(signal.SIGINT, h)
    return 1
}
extern pure fn release(h: Mark) = @py { return 1 }
component Once {
  let h = effect grab("x") undo release(h)
}
"""

#: a composition whose host bodies touch no signal: the baseline check must
#: stay clean.
CLEAN = """pub extern pure fn ok() -> Int = @py { return 1 }
pub extern pure fn ok2() -> Int = @py { return 1 }
component Once {
  let h = effect ok() undo ok2()
}
"""

DEADLINE_S = 60


def _run_once(tmp_path, source: str) -> subprocess.CompletedProcess:
    rvl = tmp_path / "app.rvl"
    rvl.write_text(source, encoding="utf-8")
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)}
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", "--once", str(rvl)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        timeout=DEADLINE_S, cwd=str(tmp_path), env=env)


def _build_driver(ir):
    """A `_Driver` on the real cordis-py backend, wired exactly as
    `run_command` wires it (the emitter + runtime imported off the backend
    path)."""
    from revl.run import _Driver  # noqa: PLC0415
    from revl._paths import backends_root, python_backend_emitter  # noqa: PLC0415

    backend_dir = backends_root() / "python"
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))
    emit = python_backend_emitter()
    import runtime as runtime_mod  # noqa: PLC0415
    from cordis import Context  # noqa: PLC0415
    from cordis.fiber import FiberState  # noqa: PLC0415

    return _Driver(ir, {}, emit, runtime_mod, Context, FiberState)


def test_teardown_reports_signal_handler_residue(tmp_path):
    """The residue proof names the signals the host body left installed."""
    result = _run_once(tmp_path, GRAB)
    out = result.stdout + result.stderr
    assert "FAIL" in out and "signals" in out, out
    assert "SIGTERM" in out and "SIGINT" in out, out
    assert "RESIDUE LEFT" in out, out
    assert "no residue — the composition left nothing behind" not in out, out


def test_teardown_restores_the_previous_handlers():
    """After teardown, `signal.getsignal` reads the pre-run handler again."""
    from revl import compile_source  # noqa: PLC0415

    watched = (signal.SIGTERM, signal.SIGINT)
    before = {sig: signal.getsignal(sig) for sig in watched}
    try:
        ir = compile_source(GRAB, "app.rvl")

        async def scenario():
            driver = _build_driver(ir)
            return await driver.hold_repl(once=True)

        assert asyncio.run(scenario()) == 0
        for sig in watched:
            assert signal.getsignal(sig) == before[sig], (
                f"{signal.Signals(sig).name} handler was not restored at "
                f"teardown: {signal.getsignal(sig)!r} != {before[sig]!r}")
    finally:
        # a base run leaves the body's handler installed; do not leak it
        # into the pytest process either way
        for sig in watched:
            signal.signal(sig, before[sig])


def test_clean_composition_keeps_the_signals_check_clean(tmp_path):
    result = _run_once(tmp_path, CLEAN)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "ok     | signals" in out and "process signal handlers back to baseline" in out, out
    assert "no residue — the composition left nothing behind" in out, out

"""issue #3868: a signal that lands inside a lifecycle test's own teardown no
longer leaves components undisposed.

#3461's runner turns the first SIGTERM/SIGINT into `RunnerStopped`, a
BaseException, which unwinds the running `lifecycle test` through the driver's
`finally` dispose loop. Two windows remained:

1. the `finally` loop guarded each dispose with `except Exception: pass`, so a
   stop signal landing during one dispose cut the loop short and skipped the
   fibers after it;
2. the `unload` step popped the fiber from `_revl_fibers` BEFORE disposing it,
   so a signal during that dispose left it invisible to the `finally` loop.

The emitted driver now (a) pops only once the dispose has returned, and (b)
records a BaseException per fiber, disposes the rest, and re-raises after the
loop. The selfhost mirror (`selfhost/emit_py.rvl`) emits the same bytes.

Each case runs `revl test` as a real subprocess and sends a real SIGTERM once
the marker file says the probed undo has started. Acceptance: every component
gets exactly one full undo mark, and the run exits 143.
"""

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = [
    pytest.mark.skipif(importlib.util.find_spec("cordis") is None,
                       reason="the cordis-py runtime is not installed"),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

COMMON = """
extern acquire fn open_h(name: Str) -> Mark undo close_h(result) = @py {
    import os
    with open(os.environ["REVL_3868_MARK"], "a") as f: f.write("acquire-" + name + "\\n")
    return name
}

extern pure fn close_h(h: Mark) = @py {
    import os, time
    with open(os.environ["REVL_3868_MARK"], "a") as f: f.write("undo-start-" + h + "\\n")
    time.sleep(float(os.environ.get("REVL_3868_UNDO_SLEEP", "0")))
    with open(os.environ["REVL_3868_MARK"], "a") as f: f.write("undo-" + h + "\\n")
}

service Probe { fn ping() -> Int }

component CompA provides pa: Probe {
  let h = effect open_h("A") undo close_h(h)
  provide pa { fn ping() = 1 }
}

component CompB provides pb: Probe {
  let h = effect open_h("B") undo close_h(h)
  provide pb { fn ping() = 1 }
}
"""

# window 2: the signal lands while the explicit `unload CompA`'s undo runs.
UNLOAD_SOURCE = COMMON + """
lifecycle test "unload window" {
  load CompA
  load CompB
  unload CompA
  assert no_residue
}
"""

# window 1: the test body passes, and the signal lands while the `finally`
# loop is disposing the first (last-loaded) fiber.
TEARDOWN_SOURCE = COMMON + """
lifecycle test "teardown window" {
  load CompA
  load CompB
  let n = call pa.ping()
  assert n == 1
}
"""


def _lines(mark: Path) -> list:
    return mark.read_text().split() if mark.exists() else []


def _wait_for(mark: Path, line: str, process: subprocess.Popen, count: int = 1) -> None:
    deadline = time.monotonic() + 120
    while _lines(mark).count(line) < count:
        if process.poll() is not None:
            out, err = process.communicate()
            pytest.fail(f"runner exited {process.returncode} before {line!r}:\n{out}\n{err}")
        if time.monotonic() > deadline:
            process.kill()
            pytest.fail(f"no {line!r} in the marker after 120s: {_lines(mark)}")
        time.sleep(0.05)


def _start(tmp_path: Path, source: str) -> "tuple[subprocess.Popen, Path]":
    src = tmp_path / "sig.rvl"
    src.write_text(source, encoding="utf-8")
    mark = tmp_path / "mark.txt"
    env = {**os.environ, "REVL_3868_MARK": str(mark), "REVL_3868_UNDO_SLEEP": "2",
           "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")}
    process = subprocess.Popen(
        [sys.executable, "-m", "revl", "test", str(src), "--backend", "py"],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return process, mark


def _finish(process: subprocess.Popen) -> "tuple[str, str]":
    try:
        return process.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        process.kill()
        out, err = process.communicate()
        pytest.fail(f"runner did not exit after the signal:\n{out}\n{err}")


def test_signal_during_an_explicit_unload_dispose_still_disposes_everything(tmp_path):
    process, mark = _start(tmp_path, UNLOAD_SOURCE)
    # the unload's undo has started and is sleeping: signal it mid-dispose
    _wait_for(mark, "undo-start-A", process)
    process.send_signal(signal.SIGTERM)
    out, err = _finish(process)
    lines = _lines(mark)
    assert lines.count("acquire-A") == 1 and lines.count("acquire-B") == 1, (lines, out, err)
    assert lines.count("undo-A") == 1 and lines.count("undo-B") == 1, (lines, out, err)
    assert process.returncode == 143, (out, err)
    # the signal was RECORDED during this test's teardown, so the test still
    # counts as finished (its disposes all ran); the recorded stop then
    # ends the run with exit 143.
    assert "stopped by SIGTERM after 1 test(s)" in out, (out, err)


def test_signal_during_the_finally_dispose_loop_still_disposes_everything(tmp_path):
    process, mark = _start(tmp_path, TEARDOWN_SOURCE)
    # the test body passed and the finally loop is disposing B (last loaded):
    # signal while B's undo sleeps; A must still be disposed after it
    _wait_for(mark, "undo-start-B", process)
    process.send_signal(signal.SIGTERM)
    out, err = _finish(process)
    lines = _lines(mark)
    assert lines.count("undo-A") == 1 and lines.count("undo-B") == 1, (lines, out, err)
    assert process.returncode == 143, (out, err)
    # the signal was RECORDED during this test's teardown, so the test still
    # counts as finished (its disposes all ran); the recorded stop then
    # ends the run with exit 143.
    assert "stopped by SIGTERM after 1 test(s)" in out, (out, err)

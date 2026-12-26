"""`revl run --watch` reloads an edit saved while the first load runs (#4254).

The watcher took its first mtime snapshot after the composition had loaded,
so a save made between the compile and the end of that load became part of
the baseline and was never reloaded. Measured on the base before the fix,
with the repro from the issue (a four-second extern holds the first load
open; the edit is saved one second in):

    fiber  | C                 | PENDING -> LOADING
    fiber  | C                 | LOADING -> ACTIVE

    == watching a.rvl ... — edit a source; Ctrl-C to quit ==

No `change detected` line ever came and `Added` never loaded; saving the
file once more reloaded it. The baseline is now taken before the compile
reads the sources (run_command) and, for a caller that supplies none, before
the first load (watch), so the first poll after the load sees the edit.
"""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _load_by_path import load_by_path  # noqa: E402

from revl import placement as _placement  # noqa: E402

_watch = load_by_path("test_watch_reload_ambient_1569",
                      ROOT / "tests" / "test_watch_reload_ambient_1569.py")
_reader = _watch._reader
_wait_for = _watch._wait_for
_edit = _watch._edit

needs_cordis = pytest.mark.skipif(
    not _placement._cordis_py_installed(),
    reason="cordis-py runtime not installed (sh backends/python/setup.sh); "
           "these drive the real py runtime")

SLOW_APP = """\
extern pure fn slow(x: Int) -> Int = @py {
    import time
    time.sleep(4)
    return x
}
component C {
  let h = effect slow(1) undo slow(1)
}
"""

EDITED_APP = SLOW_APP + "\ncomponent Added {\n}\n"


@needs_cordis
def test_an_edit_saved_during_the_first_load_is_reloaded(tmp_path):
    """The issue's repro, end to end: the edit lands inside the first load
    (the slow extern holds it open), and the first poll after the banner must
    see it — on the base it was absorbed into the baseline and never seen."""
    app = tmp_path / "app.rvl"
    app.write_text(SLOW_APP, encoding="utf-8")
    # unbuffered: the watch banner is a plain print, block-buffered on a pipe
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [sys.executable, "-m", "revl", "run", str(app), "--watch"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, env=env)
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_reader, args=(proc.stdout, lines),
                     daemon=True).start()
    seen: list = []
    try:
        # the first load is running; the slow extern holds it open ~4 s
        assert _wait_for(lines, seen, "PENDING -> LOADING", timeout=60), \
            "".join(seen)
        _edit(app, EDITED_APP)
        assert _wait_for(lines, seen, "== watching", timeout=60), "".join(seen)
        # the edit predates the banner, so the first poll must see it; on the
        # base it was absorbed into the baseline and this wait times out
        assert _wait_for(lines, seen, "change detected", timeout=30), \
            "".join(seen)
        # the reloaded generation carries the added component
        assert _wait_for(lines, seen, "Added", "LOADING -> ACTIVE",
                        timeout=60), "".join(seen)
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=90)
        except subprocess.TimeoutExpired:
            proc.kill()
    _wait_for(lines, seen, "\0", timeout=30)    # drain to EOF
    out = "".join(seen)
    assert "no residue — the composition left nothing behind" in out, out


PLUMBING_SCRIPT = '''
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
app = Path(sys.argv[2])

import revl.run as run

before = app.stat().st_mtime_ns
real_compile = run.compile_files


def editing_compile(files, *a, **k):
    ir = real_compile(files, *a, **k)
    time.sleep(0.05)  # let the clock move past the baseline snapshot
    app.write_text(app.read_text(encoding="utf-8")
                   + "\\n// edited during compile\\n", encoding="utf-8")
    return ir


run.compile_files = editing_compile
captured = {}


class FakeDriver:
    def __init__(self, *a, **k):
        pass

    async def watch(self, files, baseline=None):
        captured["baseline"] = baseline
        return 0


run._Driver = FakeDriver
rc = run.run_command(SimpleNamespace(files=[str(app)], watch=True))
baseline = captured.get("baseline")
print("RC", rc)
print("BEFORE", before)
print("BASELINE", None if baseline is None
      else baseline.get(app.resolve()))
print("NOW", app.stat().st_mtime_ns)
'''

PLUMBING_APP = """\
service S { fn get() -> Int }
component C provides s: S {
  provide s { fn get() = 1 }
}
"""


@needs_cordis
def test_the_watch_baseline_predates_the_compile(tmp_path):
    """run_command hands watch a baseline snapshotted before the compile read
    the sources: an edit saved while the compile runs must not be part of it.
    On the base no baseline is passed at all."""
    app = tmp_path / "app.rvl"
    app.write_text(PLUMBING_APP, encoding="utf-8")
    script = tmp_path / "plumbing.py"
    script.write_text(PLUMBING_SCRIPT, encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    done = subprocess.run(
        [sys.executable, str(script), str(ROOT / "src"), str(app)],
        capture_output=True, text=True, timeout=180, env=env)
    out = done.stdout
    assert done.returncode == 0, out + done.stderr
    fields = dict(line.split(" ", 1) for line in out.splitlines()
                  if line[:1] in "RBAN" and " " in line)
    assert fields.get("RC") == "0", out
    assert fields.get("BASELINE") not in (None, "None"), \
        f"no baseline reached watch: {out}"
    before, baseline, now = (int(fields[k]) for k in ("BEFORE", "BASELINE", "NOW"))
    assert now != before, "the edit during the compile did not land"
    assert baseline == before, \
        f"baseline {baseline} is not the pre-compile mtime {before}: {out}"

"""`revl test` tears the composition down when the runner is signalled (#3461).

A SIGTERM or SIGINT used to end the py runner with no unwind: the `undo` of a
component loaded by the running `lifecycle test` never ran. The runner now
turns the first signal into an exception that unwinds through the lifecycle
driver's `finally` (its dispose loop), exits 143 or 130, and only records a
second signal that arrives while that teardown runs, so an `undo` in progress
is never cut short.

Each case runs `revl test` as a subprocess so the signal is real. Timing is
driven by a marker file the host externs append to, never by a sleep: the
signal is sent once the marker says the second test is blocked (or the undo
has started), and the externs' own sleeps are only the window being probed.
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

SOURCE = """
extern pure fn close_h(h: ProbeHandle) = @py {
    import os, time
    with open(os.environ["REVL_3461_MARK"], "a") as f: f.write("undo-start\\n")
    time.sleep(float(os.environ.get("REVL_3461_UNDO_SLEEP", "0")))
    with open(os.environ["REVL_3461_MARK"], "a") as f: f.write("undo\\n")
}

extern acquire fn open_h(name: Str) -> ProbeHandle undo close_h(result) = @py {
    import os
    with open(os.environ["REVL_3461_MARK"], "a") as f: f.write("acquire\\n")
    return 1
}

extern pure fn block() -> Int = @py {
    import os, time
    with open(os.environ["REVL_3461_MARK"], "a") as f: f.write("blocking\\n")
    time.sleep(120)
    return 0
}

service Probe {
  fn wait() -> Int
}

component Holder provides probe: Probe {
  let h = effect open_h("x") undo close_h(h)
  provide probe {
    fn wait() = block()
  }
}

lifecycle test "first" {
  load Holder
  unload Holder
  assert no_residue
}

lifecycle test "second" {
  load Holder
  let r = call probe.wait()
  assert r == 0
  unload Holder
}
"""


def _lines(mark: Path) -> list:
    return mark.read_text(encoding="utf-8").split() if mark.exists() else []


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


def _start(tmp_path: Path, undo_sleep: float) -> "tuple[subprocess.Popen, Path]":
    source = tmp_path / "sig.rvl"
    source.write_text(SOURCE)
    mark = tmp_path / "mark.txt"
    env = {**os.environ, "REVL_3461_MARK": str(mark),
           "REVL_3461_UNDO_SLEEP": str(undo_sleep),
           "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")}
    process = subprocess.Popen(
        [sys.executable, "-m", "revl", "test", str(source), "--backend", "py"],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return process, mark


def _finish(process: subprocess.Popen) -> "tuple[str, str]":
    try:
        return process.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        process.kill()
        out, err = process.communicate()
        pytest.fail(f"runner did not exit after the signal:\n{out}\n{err}")


# The first test loads and unloads (acquire, undo-start, undo), so the second
# test's own acquire is the second "acquire" line, and its undo the second "undo".
@pytest.mark.parametrize("signum, code, name", [
    (signal.SIGTERM, 143, "SIGTERM"),
    (signal.SIGINT, 130, "SIGINT"),
])
def test_a_signal_during_a_test_runs_its_undo(tmp_path, signum, code, name):
    process, mark = _start(tmp_path, undo_sleep=0)
    _wait_for(mark, "blocking", process)
    process.send_signal(signum)
    out, err = _finish(process)
    assert _lines(mark) == ["acquire", "undo-start", "undo",
                            "acquire", "blocking", "undo-start", "undo"], (out, err)
    assert process.returncode == code, (out, err)
    assert f"stopped by {name} after 1 test(s)" in out, (out, err)
    assert "second signal" not in out + err


def test_a_second_signal_during_the_undo_is_only_recorded(tmp_path):
    process, mark = _start(tmp_path, undo_sleep=2)
    _wait_for(mark, "blocking", process)
    process.send_signal(signal.SIGTERM)
    # the second test's undo has started and is sleeping: signal it again
    _wait_for(mark, "undo-start", process, count=2)
    process.send_signal(signal.SIGTERM)
    out, err = _finish(process)
    lines = _lines(mark)
    assert lines.count("undo") == 2 and lines[-1] == "undo", (lines, out, err)
    assert process.returncode == 143, (out, err)
    assert "teardown in progress; the composition is being unloaded" in err, (out, err)
    assert "stopped by SIGTERM after 1 test(s)" in out, (out, err)
    assert "second signal" in out, (out, err)


# The ts tier: the runner forwards the signal to vitest's process group, SIGTERM
# first and SIGKILL after a grace period. Driven through `_ts_foreground` with a
# shell child standing in for vitest, in a subprocess so a runner that does not
# handle the signal dies there and not in pytest.
_TS_DRIVER = """
import sys
from pathlib import Path
from revl import test as T
T._ts_foreground(sys.argv[3:], Path(sys.argv[1]), int(sys.argv[2]))
print("returned")
"""

# The stand-in for vitest: a python child, so its reaction to SIGTERM does not
# depend on how a shell defers a trap while it waits on a foreground command.
_TS_CHILD = """
import os, signal, sys, time
mark, pidfile, mode = sys.argv[1:4]
open(pidfile, "w").write(str(os.getpid()))
def term(_signum, _frame):
    with open(mark, "a") as f: f.write("term\\n")
    if mode == "exit":
        sys.exit(0)
# "exit" stops on SIGTERM, "note" records it and keeps running, "ignore" ignores it
signal.signal(signal.SIGTERM, signal.SIG_IGN if mode == "ignore" else term)
with open(mark, "a") as f: f.write("ready\\n")
while True:
    time.sleep(0.1)
"""


def _run_ts_child(tmp_path: Path, mark: Path, mode: str,
                  bound: int) -> "tuple[subprocess.Popen, Path]":
    pidfile = tmp_path / "ts-child.pid"
    child = tmp_path / "ts_child.py"
    child.write_text(_TS_CHILD)
    env = {**os.environ,
           "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", "")}
    process = subprocess.Popen(
        [sys.executable, "-c", _TS_DRIVER, str(tmp_path), str(bound),
         sys.executable, str(child), str(mark), str(pidfile), mode],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return process, pidfile


def _reap_group(pidfile: Path) -> None:
    """Take the child group down if the runner left it running."""
    try:
        os.killpg(int(pidfile.read_text(encoding="utf-8").strip()), signal.SIGKILL)
    except (OSError, ValueError):
        pass


def _group_alive(group: int) -> bool:
    """Whether the group still has a member after a short settle: a killed
    grandchild is reaped by init asynchronously, so it may linger briefly."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return False
        time.sleep(0.05)
    return True


def test_ts_forwards_sigterm_to_the_vitest_group(tmp_path):
    mark = tmp_path / "ts-mark.txt"
    process, pidfile = _run_ts_child(tmp_path, mark, "exit", bound=600)
    try:
        _wait_for(mark, "ready", process)
        process.send_signal(signal.SIGTERM)
        out, err = _finish(process)
    finally:
        _reap_group(pidfile)
    assert "term" in _lines(mark), (out, err)
    assert process.returncode == 143, (out, err)
    assert "stopped by SIGTERM during the ts tier's vitest run" in out, (out, err)


def test_ts_sends_sigkill_after_the_grace_period(tmp_path):
    mark = tmp_path / "ts-mark.txt"
    process, pidfile = _run_ts_child(tmp_path, mark, "ignore", bound=30)
    try:
        _wait_for(mark, "ready", process)
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        out, err = _finish(process)
        waited = time.monotonic() - started
        assert not _group_alive(int(pidfile.read_text(encoding="utf-8").strip())), "the group survived"
    finally:
        _reap_group(pidfile)
    assert process.returncode == 143, (out, err)
    # a 30 s bound gives the 5 s minimum grace: the child ignores SIGTERM
    # and is gone only because SIGKILL followed it
    assert 4.5 <= waited < 30, waited


def test_ts_sigterm_during_the_timeout_grace_still_kills_the_group(tmp_path):
    """The bound fires, the group is sent SIGTERM and ignores it; a SIGTERM to
    the runner inside the grace must not cut the SIGKILL that follows."""
    mark = tmp_path / "ts-mark.txt"
    process, pidfile = _run_ts_child(tmp_path, mark, "note", bound=2)
    try:
        _wait_for(mark, "ready", process)
        # "term" in the marker: the bound fired and the grace has begun
        _wait_for(mark, "term", process)
        process.send_signal(signal.SIGTERM)
        out, err = _finish(process)
        assert not _group_alive(int(pidfile.read_text(encoding="utf-8").strip())), "the group survived"
    finally:
        _reap_group(pidfile)
    assert process.returncode == 143, (out, err)
    assert "stopped by SIGTERM during the ts tier's vitest run" in out, (out, err)
    assert "Traceback" not in err, err

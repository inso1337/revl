"""`revl run` on the py tier stops cleanly on SIGTERM and SIGINT (#3437).

WHAT WAS WRONG. A composition held live by `revl run` could only be stopped
cleanly by closing stdin or typing `:q`. With stdin held open, SIGTERM ended
the process with exit 143 and no teardown (every `undo` skipped), and SIGINT
was not acted on at all: the prompt's `input()` sat in a default-executor
thread that the interpreter joins at exit. A service manager, a container
runtime and a closed terminal all stop a process this way, so the "no residue"
proof was never reached on a normal stop.

WHAT HOLDS NOW. SIGTERM and SIGINT run the same teardown as `:q`: every
`undo` in order, the residue proof, then exit 0. A second signal during the
teardown forces the exit.
"""

from __future__ import annotations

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
    pytest.mark.skipif(
        importlib.util.find_spec("cordis") is None,
        reason="the py tier needs the cordis-py runtime (backends/python/setup.sh)",
    ),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

#: the acquire lands at boot; its `undo` writes the marker when teardown
#: replays it, so the marker is the proof the undo ran.
COMPOSITION = """pub extern pure fn grab() -> Int = @py { return 1 }
pub extern pure fn release() -> Int = @py {
    with open(%(marker)r, "w") as handle:
        handle.write("released")
    return 1
}
component Holder {
  let h = effect grab() undo release()
}
"""

# Generous for a loaded machine, tiny against the hang the pin guards.
BOOT_DEADLINE_S = 60
STOP_DEADLINE_S = 30


#: the undo outlasts the test: only a second signal can end this run early.
SLOW_COMPOSITION = COMPOSITION.replace(
    '    with open(%(marker)r, "w") as handle:',
    '    import time\n    time.sleep(120)\n    with open(%(marker)r, "w") as handle:')


def _spawn(tmp_path, source):
    marker = tmp_path / "undo.marker"
    rvl = tmp_path / "app.rvl"
    rvl.write_text(source % {"marker": str(marker)}, encoding="utf-8")
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)}
    log = tmp_path / "run.log"
    sink = log.open("w", encoding="utf-8")
    # stdin is a pipe nobody writes to or closes unless the test says so: it is
    # held open, so the prompt is waiting on it when the signal arrives.
    proc = subprocess.Popen(
        [sys.executable, "-m", "revl", "run", str(rvl)],
        stdin=subprocess.PIPE, stdout=sink, stderr=subprocess.STDOUT,
        text=True, cwd=str(tmp_path), env=env)
    sink.close()
    return proc, log, marker


def _wait_live(proc, log):
    deadline = time.monotonic() + BOOT_DEADLINE_S
    while "== live" not in log.read_text(encoding="utf-8"):
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            proc.wait()
            pytest.fail("the composition never reached the prompt:\n"
                        + log.read_text(encoding="utf-8"))
        time.sleep(0.1)
    # let the prompt start waiting on stdin
    time.sleep(0.5)


def _wait_exit(proc, log, what):
    try:
        proc.wait(timeout=STOP_DEADLINE_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail(f"still running {STOP_DEADLINE_S}s after {what}:\n"
                    + log.read_text(encoding="utf-8"))
    finally:
        proc.stdin.close()
    return proc.returncode, log.read_text(encoding="utf-8")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT],
                         ids=["SIGTERM", "SIGINT"])
def test_signal_runs_the_undo_and_the_residue_proof(tmp_path, signum):
    proc, log, marker = _spawn(tmp_path, COMPOSITION)
    _wait_live(proc, log)
    assert not marker.exists()
    proc.send_signal(signum)
    code, out = _wait_exit(proc, log, signal.Signals(signum).name)
    assert marker.exists(), out
    assert marker.read_text(encoding="utf-8") == "released"
    assert "== teardown" in out, out
    assert "no residue" in out, out
    assert "RESIDUE LEFT" not in out, out
    assert code == 0, (code, out)


def test_second_signal_during_teardown_forces_the_exit(tmp_path):
    proc, log, marker = _spawn(tmp_path, SLOW_COMPOSITION)
    _wait_live(proc, log)
    proc.send_signal(signal.SIGTERM)
    deadline = time.monotonic() + BOOT_DEADLINE_S
    while "== teardown" not in log.read_text(encoding="utf-8"):
        assert time.monotonic() < deadline, log.read_text(encoding="utf-8")
        time.sleep(0.1)
    proc.send_signal(signal.SIGTERM)
    code, out = _wait_exit(proc, log, "a second SIGTERM")
    assert code == 128 + signal.SIGTERM, (code, out)
    assert not marker.exists()


def test_quit_command_and_end_of_input_still_tear_down(tmp_path):
    for sub, feed in (("q", ":q\n"), ("eof", "")):
        work = tmp_path / sub
        work.mkdir()
        proc, log, marker = _spawn(work, COMPOSITION)
        _wait_live(proc, log)
        if feed:
            proc.stdin.write(feed)
            proc.stdin.flush()
        proc.stdin.close()
        code, out = _wait_exit(proc, log, f"stdin {sub}")
        assert code == 0 and marker.exists(), (sub, code, out)
        assert "no residue" in out, (sub, out)


# ---------------------------------------------------------------- revl serve

SERVED = COMPOSITION + """service Counter { fn next() -> Int }
component CounterSvc provides counter: Counter {
  provide counter { fn next() = 42 }
}
"""


def _free_port():
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _spawn_serve(tmp_path, *flags):
    marker = tmp_path / "undo.marker"
    rvl = tmp_path / "app.rvl"
    rvl.write_text(SERVED % {"marker": str(marker)}, encoding="utf-8")
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)}
    err = tmp_path / "serve.err"
    sink = err.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "revl", "serve", *flags, str(rvl)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sink,
        text=True, cwd=str(tmp_path), env=env)
    sink.close()
    return proc, err, marker


def _finish(proc, err, what):
    try:
        proc.wait(timeout=STOP_DEADLINE_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail(f"still running {STOP_DEADLINE_S}s after {what}:\n"
                    + err.read_text(encoding="utf-8"))
    finally:
        proc.stdin.close()
        proc.stdout.close()
    return proc.returncode, err.read_text(encoding="utf-8")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT],
                         ids=["SIGTERM", "SIGINT"])
def test_serve_http_signal_runs_the_undo(tmp_path, signum):
    proc, err, marker = _spawn_serve(tmp_path, "--http", "--port", str(_free_port()))
    deadline = time.monotonic() + BOOT_DEADLINE_S
    while "public operation(s)" not in err.read_text(encoding="utf-8"):
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            proc.wait()
            pytest.fail("never served:\n" + err.read_text(encoding="utf-8"))
        time.sleep(0.1)
    time.sleep(0.5)
    assert not marker.exists()
    proc.send_signal(signum)
    code, out = _finish(proc, err, signal.Signals(signum).name)
    assert marker.exists(), out
    assert "teardown: no residue" in out, out
    assert code == 0, (code, out)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT],
                         ids=["SIGTERM", "SIGINT"])
def test_serve_mcp_signal_runs_the_undo(tmp_path, signum):
    proc, err, marker = _spawn_serve(tmp_path, "--mcp")
    # an answered request proves the composition is booted and the server is
    # waiting on the next line of the held-open stdin
    proc.stdin.write('{"jsonrpc": "2.0", "id": 1, "method": "initialize", '
                     '"params": {}}\n')
    proc.stdin.flush()
    assert proc.stdout.readline(), err.read_text(encoding="utf-8")
    assert not marker.exists()
    proc.send_signal(signum)
    code, out = _finish(proc, err, signal.Signals(signum).name)
    assert marker.exists(), out
    assert "teardown: no residue" in out, out
    assert code == 0, (code, out)


def test_serve_http_second_signal_during_teardown_forces_the_exit(tmp_path):
    slow = SERVED.replace(
        '    with open(%(marker)r, "w") as handle:',
        '    import time\n    time.sleep(120)\n    with open(%(marker)r, "w") as handle:')
    marker = tmp_path / "undo.marker"
    rvl = tmp_path / "app.rvl"
    rvl.write_text(slow % {"marker": str(marker)}, encoding="utf-8")
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)}
    err = tmp_path / "serve.err"
    with err.open("w", encoding="utf-8") as sink:
        proc = subprocess.Popen(
            [sys.executable, "-m", "revl", "serve", "--http", "--port",
             str(_free_port()), str(rvl)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sink,
            text=True, cwd=str(tmp_path), env=env)
    deadline = time.monotonic() + BOOT_DEADLINE_S
    while "public operation(s)" not in err.read_text(encoding="utf-8"):
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            proc.wait()
            pytest.fail("never served:\n" + err.read_text(encoding="utf-8"))
        time.sleep(0.1)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    # the undo sleeps: give the teardown time to be inside it, then force
    time.sleep(3)
    assert proc.poll() is None
    proc.send_signal(signal.SIGTERM)
    code, out = _finish(proc, err, "a second SIGTERM")
    assert code == 128 + signal.SIGTERM, (code, out)
    assert not marker.exists()


# The stop handlers this run installs for itself must not hide a handler a
# host body installed at load from the #3445 residue check, and must not be
# reported as residue when nothing else touched the signals. Held runs (the
# REPL waits for `:q`), not --once, since only a held run installs them.
SIGNAL_GRAB = """extern acquire fn grab(name: Str) -> Mark undo release(result) = @py {
    import signal
    def h(signum, frame):
        pass
    signal.signal(signal.SIGTERM, h)
    return 1
}
extern pure fn release(h: Mark) = @py { return 1 }
component Once {
  let h = effect grab("x") undo release(h)
}
"""

SIGNAL_CLEAN = """pub extern pure fn ok() -> Int = @py { return 1 }
pub extern pure fn ok2() -> Int = @py { return 1 }
component Once {
  let h = effect ok() undo ok2()
}
"""


def _held_run(tmp_path, source: str, stdin_text: str) -> subprocess.CompletedProcess:
    rvl = tmp_path / "app.rvl"
    rvl.write_text(source, encoding="utf-8")
    env = {**os.environ,
           "PYTHONPATH": os.pathsep.join(
               p for p in (str(ROOT / "src"), os.environ.get("PYTHONPATH", "")) if p)}
    return subprocess.run(
        [sys.executable, "-m", "revl", "run", str(rvl)],
        input=stdin_text, capture_output=True, text=True,
        timeout=BOOT_DEADLINE_S, cwd=str(tmp_path), env=env)


def test_held_run_reports_a_host_body_signal_handler(tmp_path):
    result = _held_run(tmp_path, SIGNAL_GRAB, ":q\n")
    out = result.stdout + result.stderr
    assert "== teardown" in out, out
    assert "SIGTERM handler left installed" in out, out
    assert "RESIDUE LEFT" in out, out


def test_held_run_with_no_signal_touched_reports_no_residue(tmp_path):
    result = _held_run(tmp_path, SIGNAL_CLEAN, ":q\n")
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "process signal handlers back to baseline" in out, out
    assert "no residue" in out, out


def test_prompt_reader_takes_no_input_past_the_line(monkeypatch):
    """The prompt's stdin reader stops at the end of the line it was asked
    for, so what follows is still on the descriptor for a host body that
    reads stdin while a call runs."""
    import asyncio  # noqa: PLC0415

    from revl.run import _StdinLines  # noqa: PLC0415

    r, w = os.pipe()
    os.write(w, b"first\nfor the host body\n")
    os.close(w)

    class _Stdin:
        encoding = "utf-8"

        def fileno(self):
            return r

    monkeypatch.setattr(sys, "stdin", _Stdin())

    async def scenario():
        lines = _StdinLines(asyncio.get_running_loop())
        first = await lines.next()
        await asyncio.sleep(0.2)  # a reader that runs ahead would do it now
        return first

    try:
        assert asyncio.run(scenario()) == "first"
        assert os.read(r, 4096) == b"for the host body\n"
    finally:
        os.close(r)


#: an op that installs a SIGTERM handler, called from the prompt while the run
#: is held (after the stop handlers are in place)
SIGNAL_ARM = """extern pure fn arm_term() -> Int = @py {
    import signal
    def h(signum, frame):
        pass
    signal.signal(signal.SIGTERM, h)
    return 1
}
service Arm {
  fn arm() -> Int
}
component A provides arm: Arm {
  provide arm {
    fn arm() = arm_term()
  }
}
"""


def test_held_run_reports_a_handler_installed_during_the_hold(tmp_path):
    result = _held_run(tmp_path, SIGNAL_ARM, "arm.arm()\n:q\n")
    out = result.stdout + result.stderr
    assert "=>                | 1" in out, out
    assert "SIGTERM handler left installed" in out, out
    assert "RESIDUE LEFT" in out, out

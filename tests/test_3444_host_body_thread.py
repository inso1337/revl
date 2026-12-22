"""The thread a host body runs on (issue #3444).

Under `revl run` a body ran on the main thread; under `revl serve --http` a
routed call ran on an HTTP handler thread, undocumented and not requestable.
Now the session's loop is owned by the process main thread under every
command: `serve --http` idles it there and each handler submits its call and
waits, one at a time under the dispatch lock. The doc table in
docs/mcp-http-transport.md says so and this file pins it, along with the
release of the lock and the turn after a raising body, a call cut short by the
owner leaving, and a SIGTERM into a blocked body.
"""

import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "mcp-http-transport.md"

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="a live Session needs the cordis-py runtime")

# every body writes `<tag>:<main|other>:<thread name>` to the sink file
SOURCE = '''
type Handle = { fd: Int }
extern local fn mark(tag: Str) -> Str = @py {
    import os, threading
    t = threading.current_thread()
    line = tag + ':' + ('main' if t is threading.main_thread() else 'other') + ':' + t.name
    with open(os.environ['REVL_3444_SINK'], 'a') as f:
        f.write(line + '\\n')
    return line
}
extern emission fn nap(ms: Int) -> Int = @py {
    import os, time
    with open(os.environ['REVL_3444_SINK'], 'a') as f:
        f.write('nap:' + str(ms) + '\\n')
    time.sleep(ms / 1000)
    return ms
}
extern emission fn boom() -> Int = @py {
    raise RuntimeError('boom')
}
extern emission async fn hang() -> Int = @py {
    import asyncio
    await asyncio.Event().wait()
    return 0
}
extern acquire fn open_h() -> Handle undo release_h(result) = @py {
    import os, threading
    t = threading.current_thread()
    with open(os.environ['REVL_3444_SINK'], 'a') as f:
        f.write('activation:' + ('main' if t is threading.main_thread() else 'other')
                + ':' + t.name + '\\n')
    return {"fd": 1}
}
extern local fn release_h(h: Handle) -> Unit = @py {
    import os
    with open(os.environ['REVL_3444_SINK'], 'a') as f:
        f.write('undo:' + str(h["fd"]) + '\\n')
    return None
}
service Probe {
  route get "/where"
  fn where() -> Str
  route post "/nap/{ms}"
  emission fn nap(ms: Int) -> Int
  route post "/boom"
  emission fn boom() -> Int
  emission async fn hang() -> Int
}
component Host provides probe: Probe {
  let h = effect open_h() undo release_h(h)
  provide probe {
    fn where() { let w = mark("call")  return w }
    fn nap(ms) { let n = emit nap(ms)  return n }
    fn boom() { let b = emit boom()  return b }
    async fn hang() = emit hang()
  }
}
'''


# ---------------------------------------------------------------- the table

def test_the_doc_pins_the_thread_table():
    text = DOC.read_text(encoding="utf-8")
    assert "## Which thread runs a body" in text
    rows = [
        "| `revl run`, `revl call`, `revl act` | main thread | main thread | py |",
        "| `revl serve --http` | main thread | main thread (handler threads submit "
        "and wait) | py |",
        "| `revl serve --mcp` | main thread | main thread | py |",
        "| any, `--backend ts` | the worker's single JS thread | same | ts |",
        "| any, `--backend rust/go/java/wasm` | the tier process's main thread | "
        "same | bridge |",
    ]
    for row in rows:
        assert row in text, row
    # the pumped-callback rule and the deferred declaration stand beside it
    assert "may only\nsubmit work through the face" in text or \
        "may only submit work through the face" in text
    assert "cannot declare that it owns the\nmain thread" in text or \
        "cannot declare that it owns the main thread" in text


# ---------------------------------------------------------------- subprocess

def _env(tmp_path) -> dict:
    (tmp_path / "tmp").mkdir(exist_ok=True)
    env = {**os.environ, "REVL_3444_SINK": str(tmp_path / "sink.log"),
           "TMPDIR": str(tmp_path / "tmp"),
           "PYTHONPATH": os.pathsep.join(
               [str(ROOT / "src")] + ([os.environ["PYTHONPATH"]]
                                      if os.environ.get("PYTHONPATH") else []))}
    env.pop("REVL_ESTOP_LATCH", None)
    return env


def _source(tmp_path) -> Path:
    path = tmp_path / "probe.rvl"
    path.write_text(SOURCE, encoding="utf-8")
    return path


def _sink(tmp_path) -> list[str]:
    sink = tmp_path / "sink.log"
    return sink.read_text(encoding="utf-8").splitlines() if sink.exists() else []


def _serve(tmp_path):
    process = subprocess.Popen(
        [sys.executable, "-m", "revl", "serve", "--http", str(_source(tmp_path)),
         "--port", "0"], cwd=str(tmp_path), env=_env(tmp_path),
        stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
    port = None
    lines = []
    deadline = time.monotonic() + 120
    while port is None and time.monotonic() < deadline:
        line = process.stderr.readline()
        if not line:
            break
        lines.append(line)
        found = re.search(r"revl serve --http: \S+ on http://127\.0\.0\.1:(\d+)", line)
        if found:
            port = int(found.group(1))
    assert port, "".join(lines)
    return process, port


def _end(process) -> str:
    if process.stderr.closed:
        return ""
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
    rest = process.stderr.read()
    process.stderr.close()
    return rest


def _request(port: int, method: str, path: str, timeout: float = 30):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method=method,
        data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return reply.status, json.loads(reply.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8"))


@needs_cordis
def test_revl_run_activates_and_undoes_on_the_main_thread(tmp_path):
    done = subprocess.run(
        [sys.executable, "-m", "revl", "run", "--once", str(_source(tmp_path))],
        cwd=str(tmp_path), env=_env(tmp_path), capture_output=True, text=True,
        timeout=300)
    assert done.returncode == 0, done.stderr
    assert _sink(tmp_path) == ["activation:main:MainThread", "undo:1"]


@needs_cordis
def test_revl_act_calls_on_the_main_thread(tmp_path):
    done = subprocess.run(
        [sys.executable, "-m", "revl", "act", str(_source(tmp_path))],
        input='{"key": "probe", "method": "where", "args": []}\n',
        cwd=str(tmp_path), env=_env(tmp_path), capture_output=True, text=True,
        timeout=300)
    assert done.returncode == 0, done.stderr
    first = json.loads(done.stdout.splitlines()[0])
    assert first.get("outcome") == "executed", first
    assert _sink(tmp_path)[:2] == ["activation:main:MainThread", "call:main:MainThread"]


@needs_cordis
def test_revl_call_activates_calls_and_undoes_on_the_main_thread(tmp_path):
    done = subprocess.run(
        [sys.executable, "-m", "revl", "call", str(_source(tmp_path)),
         "probe.where", "--quiet"],
        cwd=str(tmp_path), env=_env(tmp_path), capture_output=True, text=True,
        timeout=300)
    assert done.returncode == 0, done.stderr
    assert done.stdout == '"call:main:MainThread"\n', done.stdout
    assert _sink(tmp_path) == ["activation:main:MainThread",
                               "call:main:MainThread", "undo:1"]


@needs_cordis
def test_serve_http_runs_a_routed_call_on_the_main_thread(tmp_path):
    process, port = _serve(tmp_path)
    try:
        status, value = _request(port, "GET", "/where")
        assert (status, value) == (200, "call:main:MainThread")
        assert _sink(tmp_path) == ["activation:main:MainThread", "call:main:MainThread"]
    finally:
        _end(process)


@needs_cordis
def test_two_concurrent_requests_run_one_after_the_other(tmp_path):
    process, port = _serve(tmp_path)
    try:
        replies = {}

        def nap(i):
            replies[i] = _request(port, "POST", "/nap/400")

        crew = [threading.Thread(target=nap, args=(i,)) for i in range(2)]
        started = time.monotonic()
        for thread in crew:
            thread.start()
        for thread in crew:
            thread.join(60)
        elapsed = time.monotonic() - started
        assert replies == {0: (200, 400), 1: (200, 400)}
        assert elapsed >= 0.75, f"two 400 ms bodies overlapped: {elapsed:.2f} s"
    finally:
        _end(process)


@needs_cordis
def test_a_raising_body_releases_the_dispatch_lock(tmp_path):
    process, port = _serve(tmp_path)
    try:
        status, body = _request(port, "POST", "/boom")
        # the raised detail stays off the wire (#3781): a 500 with a reference
        assert status == 500 and body["code"] == "internal_error", body
        assert "boom" not in body["message"], body
        assert _request(port, "GET", "/where") == (200, "call:main:MainThread")
    finally:
        _end(process)


@needs_cordis
def test_sigterm_into_a_blocked_body_tears_the_composition_down(tmp_path):
    process, port = _serve(tmp_path)
    try:
        reply = {}
        blocked = threading.Thread(
            target=lambda: reply.update(got=_request(port, "POST", "/nap/20000",
                                                     timeout=60)))
        blocked.start()
        deadline = time.monotonic() + 60
        while "nap:20000" not in _sink(tmp_path) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert "nap:20000" in _sink(tmp_path), "the body is asleep on the main thread"
        time.sleep(0.2)
        process.send_signal(signal.SIGTERM)
        code = process.wait(timeout=30)
        rest = _end(process)
        blocked.join(10)
        assert code == 0, rest
        assert "revl serve --http: torn down, noResidue=true" in rest, rest
        assert "Traceback" not in rest, rest
        assert _sink(tmp_path) == ["activation:main:MainThread", "nap:20000", "undo:1"]
        status, body = reply["got"]
        assert status == 400 and "shutting down" in json.dumps(body), body
    finally:
        _end(process)


# ---------------------------------------------------------------- in process

@needs_cordis
def test_a_body_exception_releases_the_turn_and_the_next_call_runs(tmp_path,
                                                                     monkeypatch):
    from revl import compile_files
    from revl.mcp import session as session_mod
    from revl.mcp.session import Session

    monkeypatch.setenv("REVL_3444_SINK", str(tmp_path / "sink.log"))
    session = Session()
    session.load(compile_files([str(_source(tmp_path))]))
    owner = threading.Thread(target=session.run_owner_loop, name="owner-3444")
    owner.start()
    try:
        with pytest.raises(Exception, match="boom"):
            session.call("probe", "boom", [])
        assert not session_mod._TURN_LOCK.locked()
        assert session.call("probe", "where", [])["result"] == "call:other:owner-3444"
        assert not session_mod._TURN_LOCK.locked()
    finally:
        session.stop_owner_loop()
        owner.join(30)
        session.unload()
    assert _sink(tmp_path)[-1] == "undo:1"


@needs_cordis
def test_a_call_pending_when_the_owner_leaves_is_refused_and_the_turn_is_free(
        tmp_path, monkeypatch):
    from revl import compile_files
    from revl.mcp import session as session_mod
    from revl.mcp.session import Session, SessionError

    monkeypatch.setenv("REVL_3444_SINK", str(tmp_path / "sink.log"))
    ir = compile_files([str(_source(tmp_path))])
    session = Session()
    session.load(ir)
    torn = {}

    def own():
        # the owner thread tears down after its idle, as `serve_http` does: the
        # pending task is cancelled there and its turn released
        session.run_owner_loop()
        torn["report"] = session.unload()

    owner = threading.Thread(target=own, name="owner-3444")
    owner.start()
    outcome = {}

    def hang():
        try:
            outcome["result"] = session.call("probe", "hang", [])
        except BaseException as exc:  # noqa: BLE001 - read by the test
            outcome["error"] = exc

    caller = threading.Thread(target=hang, name="caller-3444")
    caller.start()
    deadline = time.monotonic() + 30
    while not session_mod._TURN_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert session_mod._TURN_LOCK.locked(), "the pending call holds the turn"
    session.stop_owner_loop()
    owner.join(60)
    caller.join(60)
    assert not owner.is_alive() and not caller.is_alive()
    error = outcome.get("error")
    assert isinstance(error, SessionError) and error.code == "SESSION_BUSY", outcome
    assert "did not finish its call" in str(error)
    assert torn["report"]["unloaded"] is True
    assert not session_mod._TURN_LOCK.locked()
    # the turn is free for another session on this thread
    sibling = Session()
    sibling.load(ir)
    try:
        assert sibling.call("probe", "where", [])["result"] == "call:main:MainThread"
    finally:
        sibling.unload()


@needs_cordis
def test_unload_from_another_thread_while_the_owner_idles(tmp_path, monkeypatch):
    """A verb that holds the turn for its whole body (`_one_turn`) and drives
    inside it, as the operator listener's `unload` and `swap` do, runs from a
    thread of its own while the owner idles the loop."""
    from revl import compile_files
    from revl.mcp import session as session_mod
    from revl.mcp.session import Session

    monkeypatch.setenv("REVL_3444_SINK", str(tmp_path / "sink.log"))
    session = Session()
    session.load(compile_files([str(_source(tmp_path))]))
    owner = threading.Thread(target=session.run_owner_loop, name="owner-3444")
    owner.start()
    try:
        assert session.call("probe", "where", [])["result"] == "call:other:owner-3444"
        report = session.unload()
        assert report["unloaded"] is True and report["noResidue"] is True, report
        assert _sink(tmp_path) == ["activation:main:MainThread", "call:other:owner-3444",
                                   "undo:1"]
        assert not session_mod._TURN_LOCK.locked()
    finally:
        session.stop_owner_loop()
        owner.join(30)
        if session.loaded:
            session.unload()


@needs_cordis
def test_swap_from_another_thread_while_the_owner_idles(tmp_path, monkeypatch):
    """The listener's `swap` holds the turn for its whole body and drives the
    old generation's undo and the new one's activation inside it, on the owner
    loop, from a thread of its own."""
    from revl import compile_files
    from revl.mcp import session as session_mod
    from revl.mcp.session import Session

    monkeypatch.setenv("REVL_3444_SINK", str(tmp_path / "sink.log"))
    session = Session()
    session.load(compile_files([str(_source(tmp_path))]))
    owner = threading.Thread(target=session.run_owner_loop, name="owner-3444")
    owner.start()
    try:
        successor = compile_files([str(_source(tmp_path))])
        swapped = session.swap(successor, agent_authored=False)
        assert swapped["loaded"] is True and swapped["generation"] == 2, swapped
        assert not session_mod._TURN_LOCK.locked()
        assert session.call("probe", "where", [])["result"] == "call:other:owner-3444"
        assert _sink(tmp_path) == ["activation:main:MainThread", "undo:1",
                                   "activation:other:owner-3444",
                                   "call:other:owner-3444"]
    finally:
        session.stop_owner_loop()
        owner.join(30)
        session.unload()
    assert _sink(tmp_path)[-1] == "undo:1"


@needs_cordis
def test_unload_from_another_thread_after_the_owner_left_a_call_pending(
        tmp_path, monkeypatch):
    """The owner on its way out cancels and runs out a pending drive, so the
    turn it borrowed comes back and a verb from another thread runs at once
    (`serve_http`'s teardown is this shape when the main thread tears down
    after a handler's call hung)."""
    from revl import compile_files
    from revl.mcp import session as session_mod
    from revl.mcp.session import Session, SessionError

    monkeypatch.setenv("REVL_3444_SINK", str(tmp_path / "sink.log"))
    session = Session()
    session.load(compile_files([str(_source(tmp_path))]))
    owner = threading.Thread(target=session.run_owner_loop, name="owner-3444")
    owner.start()
    outcome = {}

    def hang():
        try:
            outcome["result"] = session.call("probe", "hang", [])
        except BaseException as exc:  # noqa: BLE001 - read by the test
            outcome["error"] = exc

    caller = threading.Thread(target=hang, name="caller-3444")
    caller.start()
    deadline = time.monotonic() + 30
    while not session_mod._TURN_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)   # the drive is pending on the owner loop
    session.stop_owner_loop()
    owner.join(60)
    caller.join(60)
    assert not owner.is_alive() and not caller.is_alive()
    error = outcome.get("error")
    assert isinstance(error, SessionError) and error.code == "SESSION_BUSY", outcome
    assert "did not finish its call" in str(error)
    assert not session_mod._TURN_LOCK.locked(), "the pending drive gave its turn back"
    started = time.monotonic()
    report = session.unload()
    assert time.monotonic() - started < 10, "unload did not wait on an orphaned turn"
    assert report["unloaded"] is True and report["noResidue"] is True, report
    assert not session_mod._TURN_LOCK.locked()
    assert _sink(tmp_path)[-1] == "undo:1"


@needs_cordis
def test_a_call_routed_as_the_owner_leaves_is_refused_and_not_started(
        tmp_path, monkeypatch):
    """A submit that lands behind the owner's stop runs no body: the loop is
    held in a callback so the stop and the call queue up in that order."""
    from revl import compile_files
    from revl.mcp import session as session_mod
    from revl.mcp.session import Session, SessionError

    monkeypatch.setenv("REVL_3444_SINK", str(tmp_path / "sink.log"))
    session = Session()
    session.load(compile_files([str(_source(tmp_path))]))
    owner = threading.Thread(target=session.run_owner_loop, name="owner-3444")
    owner.start()
    deadline = time.monotonic() + 30
    while session._owner_thread is None and time.monotonic() < deadline:
        time.sleep(0.01)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        held.set()
        release.wait(30)

    session._loop.call_soon_threadsafe(hold)
    assert held.wait(30)
    outcome = {}

    def routed():
        try:
            outcome["result"] = session.call("probe", "where", [])
        except BaseException as exc:  # noqa: BLE001 - read by the test
            outcome["error"] = exc

    session.stop_owner_loop()   # queued first, behind the held callback
    caller = threading.Thread(target=routed, name="caller-3444")
    caller.start()
    while not session_mod._TURN_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)   # the call's submit is queued behind the stop
    release.set()
    owner.join(60)
    caller.join(60)
    assert not owner.is_alive() and not caller.is_alive()
    error = outcome.get("error")
    assert isinstance(error, SessionError) and error.code == "SESSION_BUSY", outcome
    assert "was not started" in str(error)
    assert not session_mod._TURN_LOCK.locked()
    assert _sink(tmp_path) == ["activation:main:MainThread"], "no body ran"
    report = session.unload()
    assert report["unloaded"] is True and report["noResidue"] is True, report


@needs_cordis
def test_a_call_submitted_in_the_iteration_an_interrupt_ends_never_starts(
        tmp_path, monkeypatch):
    """A task created in the loop iteration a KeyboardInterrupt cuts short has
    had no step when the owner leaves: it is still cancelled and settled, its
    waiter answered, and its body never runs during the settle. Made
    deterministic by raising the interrupt from a loop callback queued right
    behind the call's submit."""
    from revl import compile_files
    from revl.mcp import session as session_mod
    from revl.mcp.session import Session, SessionError

    monkeypatch.setenv("REVL_3444_SINK", str(tmp_path / "sink.log"))
    session = Session()
    session.load(compile_files([str(_source(tmp_path))]))
    left = {}

    def own():
        try:
            session.run_owner_loop()
        except KeyboardInterrupt:
            left["interrupted"] = True

    owner = threading.Thread(target=own, name="owner-3444")
    owner.start()
    deadline = time.monotonic() + 30
    while session._owner_thread is None and time.monotonic() < deadline:
        time.sleep(0.01)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        held.set()
        release.wait(30)

    def interrupt() -> None:
        raise KeyboardInterrupt

    session._loop.call_soon_threadsafe(hold)
    assert held.wait(30)
    outcome = {}

    def routed():
        try:
            outcome["result"] = session.call("probe", "where", [])
        except BaseException as exc:  # noqa: BLE001 - read by the test
            outcome["error"] = exc

    caller = threading.Thread(target=routed, name="caller-3444")
    caller.start()
    while not session_mod._TURN_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)   # the call's submit is queued behind the held callback
    session._loop.call_soon_threadsafe(interrupt)   # and the interrupt behind it
    release.set()
    owner.join(60)
    caller.join(60)
    assert not owner.is_alive() and not caller.is_alive()
    assert left == {"interrupted": True}
    error = outcome.get("error")
    assert isinstance(error, SessionError) and error.code == "SESSION_BUSY", outcome
    assert "did not finish its call" in str(error)
    assert not session_mod._TURN_LOCK.locked()
    assert _sink(tmp_path) == ["activation:main:MainThread"], "no body ran"
    report = session.unload()
    assert report["unloaded"] is True and report["noResidue"] is True, report
    assert _sink(tmp_path)[-1] == "undo:1"


@needs_cordis
def test_a_sync_drive_from_the_owner_loop_is_refused_by_name(tmp_path, monkeypatch):
    """The pumped-callback rule: a loop callback that calls `Session.call`
    directly gets `SESSION_BUSY`, not asyncio's "already running"."""
    from revl import compile_files
    from revl.mcp.session import Session, SessionError

    monkeypatch.setenv("REVL_3444_SINK", str(tmp_path / "sink.log"))
    session = Session()
    session.load(compile_files([str(_source(tmp_path))]))
    seen = {}

    def callback():
        try:
            session.call("probe", "where", [])
        except BaseException as exc:  # noqa: BLE001 - read by the test
            seen["error"] = exc
        session.stop_owner_loop()

    owner = threading.Thread(target=session.run_owner_loop,
                             kwargs={"then": callback}, name="owner-3444")
    owner.start()
    owner.join(30)
    try:
        error = seen.get("error")
        assert isinstance(error, SessionError) and error.code == "SESSION_BUSY", seen
        assert "re-entry" in str(error)
    finally:
        session.unload()

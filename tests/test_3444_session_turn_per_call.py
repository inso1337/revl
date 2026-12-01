"""The session turn is taken once per call under an owner loop (issue #3444).

`revl serve --http` idles the session's loop on an owner thread; a call from
another thread is submitted to it and waited for. The process's session turn
(#3380) is taken by the submitting thread for that one call and lent to the
owner for the drive, and held across two calls nowhere: while the face is
idle, an embedder's second session takes the turn at once, and a served call
and a sibling's calls interleave without either seeing the other's owner.
Built from the #3380 probe source.
"""

import importlib.util
import sys
import threading
import time
import types

import pytest

from revl import compile_files
from revl.mcp import session as session_mod
from revl.mcp.session import Session

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="a live Session needs the cordis-py runtime")

HOOK = "_revl_3444_hook"
OWNER = "owner-3444"

SOURCE = f"""
extern emission[probe] fn whose() -> Int = @py {{
  import {HOOK}
  return {HOOK}.fn()
}}
service Echo {{ emission[probe] fn owner() -> Int }}
component Plain provides echo: Echo {{
  provide echo {{
    fn owner() {{
      let o = emit whose()
      return o
    }}
  }}
}}
"""


def _owner_id() -> int:
    owner = sys.modules["runtime"].session_owner()
    return id(owner) if owner is not None else 0


@pytest.fixture
def hook(tmp_path):
    module = types.ModuleType(HOOK)
    module.fn = _owner_id
    sys.modules[HOOK] = module
    path = tmp_path / "echo.rvl"
    path.write_text(SOURCE)
    module.ir = compile_files([str(path)])
    try:
        yield module
    finally:
        del sys.modules[HOOK]


@pytest.fixture
def served(hook):
    """A session whose loop idles on an owner thread, as `serve_http` runs it;
    calls from the test thread are the handler's."""
    session = Session()
    session.load(hook.ir)
    owner = threading.Thread(target=session.run_owner_loop, name=OWNER)
    owner.start()
    try:
        yield session
    finally:
        session.stop_owner_loop()
        owner.join(30)
        session.unload()


def _owner_call(session) -> int:
    return session.call("echo", "owner", [], raw=True)["result"]


def _blocking_on_owner(release, entered):
    """A hook body that blocks only when it runs on the owner thread."""
    def fn():
        if threading.current_thread().name == OWNER:
            entered.set()
            assert release.wait(30)
        return _owner_id()
    return fn


def test_a_served_call_runs_on_the_owner_thread_and_the_turn_is_free_after(
        served, hook):
    seen = {}
    hook.fn = lambda: (seen.setdefault("thread", threading.current_thread().name),
                       _owner_id())[1]
    assert _owner_call(served) == id(served._owner)
    assert seen["thread"] == OWNER
    assert not session_mod._TURN_LOCK.locked(), "held across calls nowhere"


def test_a_second_session_calls_at_once_while_the_face_is_idle(served, hook):
    sibling = Session()
    sibling.load(hook.ir)
    try:
        started = time.monotonic()
        assert _owner_call(sibling) == id(sibling._owner)
        assert time.monotonic() - started < 1.0
    finally:
        sibling.unload()


def test_the_turn_is_released_at_the_end_of_a_blocked_served_call(served, hook):
    release, entered = threading.Event(), threading.Event()
    hook.fn = _blocking_on_owner(release, entered)
    sibling = Session()
    sibling.load(hook.ir)
    out = {}

    def routed():
        out["served"] = _owner_call(served)

    def sibling_call():
        out["sibling"] = _owner_call(sibling)
        out["sibling_done"] = time.monotonic()

    handler = threading.Thread(target=routed, name="handler-3444")
    handler.start()
    assert entered.wait(30)
    assert session_mod._TURN_LOCK.locked(), "the served call holds the turn"
    waiter = threading.Thread(target=sibling_call, name="sibling-3444")
    waiter.start()
    time.sleep(0.3)
    assert "sibling" not in out, "the sibling waits while the served call runs"
    release.set()
    handler.join(30)
    released = time.monotonic()
    waiter.join(30)
    try:
        assert out["served"] == id(served._owner)
        assert out["sibling"] == id(sibling._owner)
        assert out["sibling_done"] - released < 1.0
    finally:
        sibling.unload()


def test_served_and_sibling_calls_interleave_each_seeing_their_own_owner(
        served, hook):
    calls = 200
    sibling = Session()
    sibling.load(hook.ir)
    seen = {}
    go = threading.Event()

    def run(name, session):
        go.wait()
        own = other = none = faults = 0
        for _ in range(calls):
            try:
                said = _owner_call(session)
            except Exception:  # noqa: BLE001
                faults += 1
                continue
            if said == id(session._owner):
                own += 1
            elif said == 0:
                none += 1
            else:
                other += 1
        seen[name] = (own, other, none, faults)

    crew = [threading.Thread(target=run, args=("served", served)),
            threading.Thread(target=run, args=("sibling", sibling))]
    for thread in crew:
        thread.start()
    go.set()
    for thread in crew:
        thread.join(300)
    try:
        assert seen == {"served": (calls, 0, 0, 0), "sibling": (calls, 0, 0, 0)}
        assert not session_mod._TURN_LOCK.locked()
    finally:
        sibling.unload()


def test_a_body_on_the_owner_loop_lends_its_turn_to_a_worker(served, hook):
    """The `truc ship` shape under serve: a body boots a scratch session on a
    worker it joins. The body runs under the turn its handler lent, and lends
    it on; the worker's session runs at once and the body gets its owner back."""
    import concurrent.futures
    import contextvars

    inner = {}

    def worker():
        second = Session()
        second.load(hook.ir)
        try:
            inner["said"] = _owner_call(second)
            inner["owner"] = id(second._owner)
        finally:
            second.unload()

    def fn():
        if threading.current_thread().name != OWNER:
            return _owner_id()
        started = time.monotonic()
        with session_mod._lend_turn():
            context = contextvars.copy_context()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(context.run, worker).result()
        inner["waited"] = time.monotonic() - started
        return _owner_id()

    hook.fn = fn
    said = _owner_call(served)
    assert inner["said"] == inner["owner"]
    assert inner["waited"] < 5.0, "the worker ran under the lent turn, not after a timeout"
    assert said == id(served._owner)
    assert not session_mod._TURN_LOCK.locked()
    assert session_mod._TURN_HOLDER["thread"] is None


@pytest.mark.skip(reason="a forked branch does not yet boot under the owner "
                         "loop: the operator verbs' owner-loop forms (design "
                         "3-host-and-runtime.md, #3444) are the prerequisite")
def test_a_fork_confirmed_under_the_owner_loop_answers_on_the_branch():
    pass

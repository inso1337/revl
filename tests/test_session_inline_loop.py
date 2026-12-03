"""A Session driven on the page's own event loop, with no JSPI (issue #3417).

In a browser page (Pyodide on emscripten) the page's event loop is always the
running one: `run_until_complete` refuses a second loop on the thread, and
`aclose`'s worker thread does not exist there. With `Session.inline_loop`
true the session drives itself on the host's running loop instead: its loop
is an `InlineLoop`, a selector-less `asyncio.BaseEventLoop` that steps the
host's running loop aside for as long as it runs and refuses (by name) a wait
that nothing inside the session can end.

On emscripten `inline_loop` defaults to true; a native host inside its own
running loop (a notebook) may take it as an option, which is what these tests
do. The default native session keeps its own selector loop and stays refused
under a running loop — the control test.

These tests need a real runtime, so the cordis-py gate is a per-test marker,
matching `test_mcp_session.py` / `test_session_awaitable_teardown.py`.
"""

import asyncio
import importlib.util
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.mcp.session import Session  # noqa: E402

needs_runtime = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the inline-loop tests need the cordis-py runtime — install "
           "it with `sh backends/python/setup.sh`, then run this file under "
           "`backends/python/.venv/bin/pytest`",
)

V1 = """
service Cache { fn size() -> Int }
component C provides cache: Cache {
  provide cache { fn size() = 42 }
}
"""

V2 = """
service Cache { fn size() -> Int }
component C provides cache: Cache {
  provide cache { fn size() = 43 }
}
"""


def _inline_session() -> Session:
    session = Session()
    session.inline_loop = True   # what emscripten gets by default
    return session


@needs_runtime
def test_default_session_refused_under_running_loop():
    """Control: the default session keeps its own selector loop, and a drive
    from inside another running loop is still refused (unchanged native
    behaviour)."""
    async def main():
        session = Session()
        assert session.inline_loop is False
        with pytest.raises(Exception):
            session.load(compile_source(V1, "<ctrl>.rvl"))

    asyncio.run(main())


@needs_runtime
def test_inline_session_runs_with_no_loop_running():
    """With no loop running at all, the inline session drives exactly like a
    plain one."""
    session = _inline_session()
    session.load(compile_source(V1, "<plain>.rvl"))
    assert session.call("cache", "size")["result"] == 42
    session.unload()


@needs_runtime
def test_load_call_swap_unload_under_running_loop():
    """The page case: the whole lifecycle runs from inside the host's running
    loop, on that one loop, no worker thread, no JSPI."""
    async def main():
        from revl.mcp.inline_loop import InlineLoop
        session = _inline_session()
        session.load(compile_source(V1, "<page>.rvl"))
        assert isinstance(session._loop, InlineLoop)
        assert session.call("cache", "size")["result"] == 42
        session.swap(compile_source(V2, "<page2>.rvl"), agent_authored=False)
        assert session.call("cache", "size")["result"] == 43
        session.unload()
        assert not session.loaded

    asyncio.run(main())


@needs_runtime
def test_timer_inside_session_under_running_loop():
    """A timer armed inside the session is slept on by the inline loop, so a
    drive that waits on the session's own clock still completes."""
    async def main():
        session = _inline_session()
        session.load(compile_source(V1, "<timer>.rvl"))
        started = time.monotonic()
        session._run(asyncio.sleep(0.05))
        assert time.monotonic() - started >= 0.05
        assert session.call("cache", "size")["result"] == 42
        session.unload()

    asyncio.run(main())


@needs_runtime
def test_wait_nothing_can_end_is_refused_by_name():
    """A wait on nothing outside the session (a socket, another thread) has
    no selector to sleep on in a page: the loop refuses with the names of the
    waiting tasks instead of hanging."""
    async def main():
        from revl.mcp.inline_loop import Stuck
        session = _inline_session()
        session.load(compile_source(V1, "<stuck>.rvl"))

        async def never_ends():
            await asyncio.Future()   # nothing can resolve this

        with pytest.raises(Stuck) as excinfo:
            session._run(never_ends())
        assert "never_ends" in str(excinfo.value)
        # the session is still drivable after the refusal
        assert session.call("cache", "size")["result"] == 42
        session.unload()

    asyncio.run(main())

"""A session loop that drives itself on the host's running loop (issue #3417).

In a browser page (Pyodide on emscripten) the page's event loop is always the
running one: `asyncio`'s `run_until_complete` refuses a second loop on the
thread, and the worker thread `Session.aclose` offloads to does not exist
there. `InlineLoop` is the session's own doing instead: a selector-less
`asyncio.BaseEventLoop` whose `run_until_complete` steps the host's running
loop aside for as long as it runs, so one thread and one event loop are
enough — no JSPI, no worker thread.

What it gives up, by design: it waits on nothing outside itself. A composition
that awaits a socket, a subprocess or another thread's
`call_soon_threadsafe` has nothing to wake it, so the loop refuses with the
names of the waiting tasks (`Stuck`) where a selector loop would sleep. That
is right for a page — there is no such thing to wait on there — and wrong as
a native default, which is why `Session.inline_loop` defaults to true only on
emscripten and a native host inside its own loop takes it as an option.

A timer armed inside the session is slept on (`time.sleep`), which holds the
calling thread: in a page's worker that is what a blocking call does anyway;
on a page's main thread it would freeze the tab.

This leans on private parts of asyncio — `asyncio._get_running_loop` /
`_set_running_loop` (documented for loop implementers; Pyodide's WebLoop
always reports itself running, which is why they are needed) and
`BaseEventLoop`'s `_selector`, `_process_events` and `_write_to_self`.
"""

import asyncio
import time

__all__ = ["InlineLoop", "Stuck"]


class Stuck(RuntimeError):
    """The inline loop has nothing left to wait on: no ready callback, no due
    timer, and no selector to sleep in. Names the tasks still waiting."""


class _NoSelector:
    """The selector of an `InlineLoop`: there is no I/O to wait on in a page,
    so `select` either sleeps out a due timer or refuses a wait nothing can
    end."""

    def __init__(self, loop):
        self._loop = loop

    def select(self, timeout=None):
        if timeout is None:
            # nothing is ready and nothing is due
            raise Stuck(self._loop.waiting())
        if timeout > 0:
            time.sleep(timeout)
        return []

    def get_map(self):
        return {}

    def close(self):
        pass


class InlineLoop(asyncio.BaseEventLoop):
    """A loop with nothing behind `select` that steps the host's running loop
    aside for as long as it runs."""

    def __init__(self):
        super().__init__()
        self._selector = _NoSelector(self)

    def waiting(self) -> str:
        """The names of the tasks that wait, for the refusal."""
        return ", ".join(sorted(t.get_coro().__qualname__
                                for t in asyncio.all_tasks(self)
                                if not t.done()))

    def run_until_complete(self, future):
        try:
            host = asyncio._get_running_loop()
        except RuntimeError:
            host = None   # no loop running on this thread: run as a plain loop
        if host is not None:
            asyncio._set_running_loop(None)
        try:
            return super().run_until_complete(future)
        finally:
            if host is not None:
                asyncio._set_running_loop(host)

    def _process_events(self, event_list):
        pass

    def _write_to_self(self):
        pass

"""Stop a runner on SIGTERM or SIGINT by unwinding it, not by dying (#3461).

Without a handler, SIGTERM ends a Python process with no `finally` at all, so
the `undo` of a component the running `lifecycle test` had loaded never ran.
`stop_on_signal` turns the FIRST SIGTERM or SIGINT into `RunnerStopped`, raised
wherever the main thread is, so the run unwinds through its own `finally`
blocks (the lifecycle driver's dispose loop today; a test's deferred calls and
a file's fixture teardown once those exist, since they are `finally` paths
too).

`RunnerStopped` is a `BaseException`: a runner's `except Exception` (the py
test loop, the dispose loop's own guard) must not swallow it and carry on.

A second signal must not cut an `undo` short, which is what the issue reports.
So before the first one is raised, both signals are switched to a handler that
only records the arrival and writes a one-line note to stderr, once. There is
deliberately no "press again to kill". The previous handlers come back when
the `with` block exits.

The helper is shared by the runners that boot a composition (`revl test` now;
`revl run` is the other side of the same gap, #3437). Off the main thread no
handler can be installed, and nothing changes.
"""

from __future__ import annotations

import os
import signal
from contextlib import contextmanager

SIGNALS = (signal.SIGTERM, signal.SIGINT)
TEARDOWN_NOTE = "teardown in progress; the composition is being unloaded"


class RunnerStopped(BaseException):
    """The runner received SIGTERM or SIGINT; unwind and exit 128 + signum."""

    def __init__(self, signum: int):
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


class Stop:
    """What `stop_on_signal` saw: the first signal and whether another came."""

    def __init__(self) -> None:
        self.signum: "int | None" = None
        self.second = False
        self._record = None  # the recording handler, once installed
        self._first = None  # the first-signal handler, for unshield()

    def shield(self) -> None:
        """Switch both signals to the recording handler from here on.

        For a teardown the runner starts itself (a ts bound that fired, say):
        a signal that arrives during it is recorded, as `signum` when it is
        the first, and cannot cut the teardown short.
        """
        if self._record is not None:
            for each in SIGNALS:
                signal.signal(each, self._record)

    def unshield(self) -> None:
        """Undo `shield`: put the first-signal handler back (teardown over).

        A shield is for ONE teardown window (issue #3868): while it is active a
        signal is only recorded, so leaving it active would stop the NEXT
        signal from raising `RunnerStopped` at all.
        """
        if self._first is not None:
            for each in SIGNALS:
                signal.signal(each, self._first)

    @property
    def name(self) -> str:
        return signal.Signals(self.signum).name if self.signum else ""

    @property
    def exit_code(self) -> int:
        """143 for SIGTERM, 130 for SIGINT: the shell's 128 + signal number."""
        return 128 + int(self.signum or 0)

    def line(self, where: str) -> str:
        """`stopped by SIGTERM <where>`, naming a recorded second signal."""
        text = f"stopped by {self.name} {where}"
        if self.second:
            text += "; a second signal arrived during teardown and was ignored"
        return text


@contextmanager
def stop_on_signal():
    """Install the handlers for the `with` block; yields the `Stop` record."""
    stop = Stop()
    noted = []

    def record(signum, _frame) -> None:
        if stop.signum is None:
            stop.signum = signum
        else:
            stop.second = True
        if not noted:
            noted.append(True)
            # os.write, not print: the main thread may be inside a write to
            # the same stream, and a buffered stream refuses a reentrant call
            try:
                os.write(2, (TEARDOWN_NOTE + "\n").encode())
            except OSError:
                pass

    def first(signum, _frame) -> None:
        stop.signum = signum
        stop.shield()
        raise RunnerStopped(signum)

    # set before `first` can run, so its shield always has a handler to install
    stop._record = record
    stop._first = first
    try:
        previous = {each: signal.signal(each, first) for each in SIGNALS}
    except ValueError:  # not the main thread: no handler can be installed
        previous = None
        stop._record = None
    try:
        yield stop
    finally:
        if previous is not None:
            # record first, so a signal that lands between the two restores
            # cannot raise out of this `finally`
            stop.shield()
            for each, handler in previous.items():
                signal.signal(each, handler)

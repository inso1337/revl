"""_run_one probes the process group before SIGKILL (issue #4486, P7-05).

WHAT WAS WRONG. `_run_one` called `_killpg(child.pgid, SIGKILL)` unconditionally
after `poll_until` returned. By then the leader has exited and been reaped, so
the OS may have recycled the process-group id — the SIGKILL could hit an
unrelated process that now holds the group. The `close` path probes with
`_group_alive(child.pgid)` before every signal for exactly this reason; the
`_run_one` site did not.

WHAT IT DOES NOW. `_run_one` checks `_group_alive(child.pgid)` before the
SIGKILL, matching the close path's probing pattern. When the group is gone
(the common case: the leader exited and left nothing behind), no signal is
sent. When the group is still alive (orphaned children remain), the SIGKILL
is sent as before.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _load_by_path import load_by_path  # noqa: E402

_backends = ROOT / "backends" / "python"
# revl_shell_host imports revl_shell_classify at module load; load it first
# under the name the import expects.
load_by_path("revl_shell_classify", _backends / "revl_shell_classify.py")
_shell = load_by_path("revl_shell_host", _backends / "revl_shell_host.py")


class _FakePopen:
    """A popen stand-in that reports the leader has exited."""

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


class _FakeChild:
    """The minimum _Child surface _run_one touches after poll_until."""

    def __init__(self, pgid=12345):
        self.pgid = pgid
        self.popen = _FakePopen()
        self.deadline = 0.0
        self.timed_out = False

    def poll_until(self, deadline):
        return True

    def settle(self, seconds):
        pass

    def outcome(self):
        return {"kind": "exited", "code": 0, "out": "", "err": "", "ms": 0}

    def _expire(self):
        pass


class _FakeTable:
    def spawn(self, cmd):
        return _FakeChild()

    def forget(self, child):
        pass


def test_run_one_sends_sigkill_when_group_still_alive():
    """Orphaned children remain: the group is alive, SIGKILL is sent."""
    table = _FakeTable()
    with mock.patch.object(_shell, "_group_alive", return_value=True), \
         mock.patch.object(_shell, "_killpg", return_value=True) as killpg:
        _shell._run_one(table, {})
    killpg.assert_called_once()
    args = killpg.call_args[0]
    assert args[0] == 12345  # the child's pgid


def test_run_one_skips_sigkill_when_group_is_gone():
    """The leader exited and left nothing: the group is dead, no SIGKILL.

    On the base this is the bug: the SIGKILL fires unconditionally and can
    hit a recycled pgid.
    """
    table = _FakeTable()
    with mock.patch.object(_shell, "_group_alive", return_value=False), \
         mock.patch.object(_shell, "_killpg", return_value=False) as killpg:
        _shell._run_one(table, {})
    killpg.assert_not_called()


def test_run_one_probes_before_killing():
    """_group_alive is consulted before _killpg, not after."""
    table = _FakeTable()
    calls = []

    def fake_alive(pgid):
        calls.append(("alive", pgid))
        return True

    def fake_killpg(pgid, sig):
        calls.append(("killpg", pgid, sig))
        return True

    with mock.patch.object(_shell, "_group_alive", side_effect=fake_alive), \
         mock.patch.object(_shell, "_killpg", side_effect=fake_killpg):
        _shell._run_one(table, {})

    assert calls[0][0] == "alive", f"expected probe first, got {calls}"
    assert calls[1][0] == "killpg", f"expected kill after probe, got {calls}"


def test_run_one_still_returns_ok_outcome():
    """The fix does not change the happy-path return value."""
    table = _FakeTable()
    with mock.patch.object(_shell, "_group_alive", return_value=False), \
         mock.patch.object(_shell, "_killpg", return_value=False):
        result = _shell._run_one(table, {})
    assert result["ok"] is True

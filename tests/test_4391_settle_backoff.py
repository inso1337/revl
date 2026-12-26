"""PERF-42 / issue #4391: the activation settle loop backs off instead of
spinning when a provision never lands.

`_Driver._settle` pumps a bounded number of event-loop turns until a
component's provided keys resolve. A well-behaved body resolves in the first
turn; a body whose provision never lands used to burn all 1000 turns as a
pure CPU spin — `sleep(0)` yields the loop but resolves nothing, so each turn
re-resolved every provided key for nothing (1000 x len(provided) resolutions
per activation). The fix keeps the first turns on the original `sleep(0)`
fast path and backs off after that, so a stuck provision costs the loop
mostly sleep instead of CPU. The 1000-turn budget is unchanged, so a body
that would have resolved on any turn still resolves.

The tests drive `_Driver._settle` directly against a stub that stands in for
the driver (the method only touches `self._resolve_provision`, the comp's
`isolate` map and the fiber's `inertia`), and record the delays the loop
asks `asyncio.sleep` for:

* a stuck provision must ask for real (positive) delays once the fast path
  is exhausted — on the base every one of the 1000 turns asks for 0;
* the fast path is untouched: a provision that lands immediately still sees
  only `sleep(0)` yields;
* a slow body that lands late in the budget still resolves — the backoff
  spaces the turns out, it does not shorten the budget.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

#: The fast-path allowance and backoff cap the fix specifies (kept as
#: literals so this file also runs against the base, which has no constants).
FAST_TURNS = 16
BACKOFF_MAX = 0.001
TURN_BUDGET = 1000


class _StubDriver:
    """Only what `_settle` touches: `_resolve_provision`."""

    def __init__(self, resolve):
        self._resolve = resolve
        self.calls = 0
        self.per_key = {}

    def _resolve_provision(self, key, realm):
        self.calls += 1
        n = self.per_key.get(key, 0) + 1
        self.per_key[key] = n
        return self._resolve(key, n)


def _run_settle(monkeypatch, resolve, provided):
    """Drive `_Driver._settle` once, recording every requested sleep delay.

    The recording wrapper yields with a real `sleep(0)` whatever delay was
    asked for, so the test stays fast; the assertion is on the requested
    delays, which is the fix itself.
    """
    import revl.run as run_mod  # noqa: PLC0415

    delays = []
    real_sleep = asyncio.sleep

    async def recording_sleep(delay):
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", recording_sleep)
    stub = _StubDriver(resolve)
    fiber = object()  # no `inertia`: the reload pump is skipped
    comp = {}  # no `isolate` map

    async def go():
        await run_mod._Driver._settle(stub, fiber, comp, list(provided))

    asyncio.run(go())
    return stub, delays


def test_a_stuck_provision_backs_off_instead_of_spinning(monkeypatch):
    # Key "a" lands, key "b" never does: every turn resolves both keys
    # (all() short-circuits only on the first None, which is always "b").
    stub, delays = _run_settle(
        monkeypatch, lambda key, n: "live" if key == "a" else None, ("a", "b"))

    # The turn budget is unchanged: 1000 turns, each re-resolving both keys.
    assert len(delays) == TURN_BUDGET
    assert stub.calls == TURN_BUDGET * 2

    # The fast path is untouched: the first turns still yield with sleep(0).
    assert all(d == 0 for d in delays[:FAST_TURNS])

    # PERF-42: after the fast path the loop must back off — ask for real
    # delays — instead of spinning 1000 turns on sleep(0). The base asks for
    # 0 every turn and fails here.
    assert any(d > 0 for d in delays[FAST_TURNS:]), (
        "PERF-42: a stuck provision spun every turn on sleep(0);"
        " the settle must back off once the fast path is exhausted")

    # The backoff is bounded: no turn asks for more than the cap, and the
    # whole stuck settle asks for about a second of sleep at most.
    assert max(delays) <= BACKOFF_MAX
    assert sum(delays) <= 1.1


def test_a_provision_that_lands_immediately_keeps_the_fast_path(monkeypatch):
    # Lands on the third resolution (the third turn's check): two yields.
    stub, delays = _run_settle(
        monkeypatch, lambda key, n: "live" if n > 2 else None, ("a",))
    assert stub.calls == 3
    assert delays == [0, 0]


def test_a_slow_body_still_resolves_within_the_turn_budget(monkeypatch):
    # Lands on the 501st resolution — deep past the fast path, well inside
    # the 1000-turn budget. The backoff must not shorten the budget.
    stub, delays = _run_settle(
        monkeypatch, lambda key, n: "live" if n > 500 else None, ("a",))
    assert stub.calls == 501
    assert len(delays) == 500

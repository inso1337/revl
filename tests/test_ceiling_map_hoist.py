"""PERF-64: ceiling_map() is hoisted out of the loop in _ceiling_violation (issue #4413).

`_ceiling_violation` called `intent.ceiling_map()` inside its second loop —
`for name in sorted(spent): if name not in intent.ceiling_map():` — constructing
a fresh dict from the intent's ceilings on every iteration. The map is now
computed once before the loop.

These tests count calls to `Intent.ceiling_map()` across a single
`_ceiling_violation` invocation with multiple spent amounts: without the hoist
every loop iteration rebuilds the map; with it the map is built once.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.cap_order import make_cap  # noqa: E402
from revl.intent import Action, Intent, Violation, _ceiling_violation  # noqa: E402


def _intent(spelling, verbs=("op",), tenant=None):
    return Intent.from_cap(make_cap(*spelling), verbs=verbs, tenant=tenant)


def _action(spelling, verb="op", amounts=(), tenant=None):
    return Action(make_cap(*spelling), verb, tuple(amounts), tenant)


def test_ceiling_map_called_once_per_ceiling_violation(monkeypatch):
    """With multiple spent amounts, ceiling_map() is called once, not per iteration."""
    intent = _intent(("model.complete", [("calls", 3), ("size", 100)]))
    # Three spent amounts. The second loop iterates all three; without the
    # hoist ceiling_map() would be called once per iteration.
    action = _action(
        ("model.complete",),
        amounts=(("calls", 2), ("size", 50), ("time", 10)),
    )

    call_count = 0
    real_ceiling_map = Intent.ceiling_map

    def counting_ceiling_map(self):
        nonlocal call_count
        call_count += 1
        return real_ceiling_map(self)

    monkeypatch.setattr(Intent, "ceiling_map", counting_ceiling_map)

    result = _ceiling_violation(intent, action)

    # "time" is not in the intent's ceilings, so this returns a Refusal.
    assert result is not None
    assert result.violation == Violation.CEILING
    assert call_count == 1, (
        f"ceiling_map() called {call_count} times during one "
        f"_ceiling_violation; hoisting should limit it to 1")


def test_ceiling_map_called_once_when_all_within_ceilings(monkeypatch):
    """When every spent amount is within its ceiling, the second loop still
    iterates all of them — ceiling_map() should still be called only once."""
    intent = _intent(("model.complete", [("calls", 3), ("size", 100)]))
    action = _action(
        ("model.complete",),
        amounts=(("calls", 2), ("size", 50)),
    )

    call_count = 0
    real_ceiling_map = Intent.ceiling_map

    def counting_ceiling_map(self):
        nonlocal call_count
        call_count += 1
        return real_ceiling_map(self)

    monkeypatch.setattr(Intent, "ceiling_map", counting_ceiling_map)

    result = _ceiling_violation(intent, action)

    assert result is None  # no violation
    assert call_count == 1, (
        f"ceiling_map() called {call_count} times during one "
        f"_ceiling_violation with 2 spent amounts; hoisting should limit it to 1")


def test_ceiling_map_hoist_preserves_refusal_behavior():
    """The hoist does not change behavior: same refusals for same inputs."""
    intent = _intent(("model.complete", [("calls", 3), ("size", 100)]))

    # Case 1: spend above ceiling
    r1 = _ceiling_violation(intent, _action(
        ("model.complete",), amounts=(("calls", 5),)))
    assert r1 is not None and r1.violation == Violation.CEILING

    # Case 2: spend on unstated ceiling
    r2 = _ceiling_violation(intent, _action(
        ("model.complete",), amounts=(("time", 10),)))
    assert r2 is not None and r2.violation == Violation.CEILING

    # Case 3: all within ceilings
    r3 = _ceiling_violation(intent, _action(
        ("model.complete",), amounts=(("calls", 2), ("size", 50))))
    assert r3 is None

    # Case 4: declared ceiling with no corresponding spend
    r4 = _ceiling_violation(intent, _action(
        ("model.complete",), amounts=(("calls", 2),)))
    assert r4 is not None and r4.violation == Violation.CEILING

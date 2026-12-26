"""Issue #4413 (PERF-64): the intent maps are built once, not per iteration.

Two findings, both pure-function rebuilds:

  * `_ceiling_violation` (src/revl/intent.py) called `intent.ceiling_map()`
    inside its `for name in sorted(spent)` loop, rebuilding the dict once per
    spent name on every refinement;
  * the MCP approval gate's `_gate_intent` (src/revl/mcp/session.py)
    re-parsed the capability spelling and reconstructed the frozen `Intent`
    per (grant, capability) pair on every class-(c) crossing.

The fix hoists the map out of the loop and memoizes the gate builder on its
exact inputs. Both builders are pure and their results immutable (a frozen
`Intent` over pair-tuples), so sharing one instance is safe. These tests
count the builds around the exact shapes and pin that the answers are
unchanged.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import cap_order  # noqa: E402
from revl.cap_order import make_cap  # noqa: E402
from revl.intent import Action, Intent, refine  # noqa: E402


def _intent(spelling, verbs=("write", "append")):
    return Intent.from_cap(make_cap(*spelling), verbs=verbs, tenant=None)


def _action(spelling, verb="write", amounts=()):
    return Action(make_cap(*spelling), verb, tuple(amounts), None, ())


def _clear_gate_cache(mcp_session):
    """Clear the memo cache when the head has one (base does not)."""
    getattr(mcp_session, "_GATE_INTENT_CACHE", {}).clear()


def test_ceiling_map_is_built_once_per_refinement(monkeypatch):
    """PERF-64 part 1: the spent loop read `ceiling_map()` per iteration, so
    one refinement of a three-ceiling intent built the map three times."""
    calls = []
    real = Intent.ceiling_map

    def counting(self):
        calls.append(1)
        return real(self)

    monkeypatch.setattr(Intent, "ceiling_map", counting)
    intent = _intent(("fs.write", [("path", "/tmp"), ("calls", 3),
                                  ("size", 100), ("time", 30)]))
    action = _action(("fs.write", [("path", "/tmp/job-42")]),
                     amounts=(("calls", 2), ("size", 50), ("time", 10)))
    assert refine(intent, action) is None
    assert len(calls) == 1, f"ceiling_map built {len(calls)} times in one refine"


def test_refusal_answers_are_unchanged(monkeypatch):
    """Anchor: hoisting the map changes no answer — an over-ceiling spend and
    an unstated-ceiling spend refuse exactly as before, and the map is still
    built only once per refine."""
    calls = []
    real = Intent.ceiling_map

    def counting(self):
        calls.append(1)
        return real(self)

    monkeypatch.setattr(Intent, "ceiling_map", counting)
    intent = _intent(("fs.write", [("path", "/tmp"), ("calls", 3)]))
    over = _action(("fs.write", [("path", "/tmp/job-42")]),
                   amounts=(("calls", 4),))
    refusal = refine(intent, over)
    assert refusal is not None and refusal.violation.name == "CEILING"
    unstated = _action(("fs.write", [("path", "/tmp/job-42")]),
                       amounts=(("size", 1),))
    refusal = refine(intent, unstated)
    assert refusal is not None and refusal.violation.name == "CEILING"
    assert len(calls) <= 2, f"ceiling_map built {len(calls)} times across two refines"


def test_gate_intent_is_built_once_per_declaration(monkeypatch):
    """PERF-64 part 2: the approval gate rebuilt the frozen Intent per
    (grant, capability) pair on every crossing; repeated calls with the same
    declaration now serve one instance and parse once."""
    from revl.mcp import session as mcp_session

    _clear_gate_cache(mcp_session)
    calls = []
    real = cap_order.parse_cap

    def counting(text, declared=None):
        calls.append(text)
        return real(text, declared)

    monkeypatch.setattr(cap_order, "parse_cap", counting)
    first = mcp_session._gate_intent("kernel.admission", {"size": 3})
    second = mcp_session._gate_intent("kernel.admission", {"size": 3})
    assert first is not None
    assert first is second, "the same declaration served two distinct Intents"
    assert len(calls) == 1, f"parsed {len(calls)} times for one declaration"


def test_gate_intent_cache_keys_on_the_exact_inputs(monkeypatch):
    """Distinct declarations build independently, and an unparseable spelling
    is cached as None rather than re-parsed on every crossing."""
    from revl.mcp import session as mcp_session

    _clear_gate_cache(mcp_session)
    calls = []
    real = cap_order.parse_cap

    def counting(text, declared=None):
        calls.append(text)
        return real(text, declared)

    monkeypatch.setattr(cap_order, "parse_cap", counting)
    a = mcp_session._gate_intent("kernel.admission", {"size": 3})
    b = mcp_session._gate_intent("kernel.admission", {"size": 4})
    c = mcp_session._gate_intent("kernel.other", {"size": 3})
    assert a is not b and a is not c and b is not c
    assert len(calls) == 3
    bad_first = mcp_session._gate_intent("", None)
    bad_second = mcp_session._gate_intent("", None)
    assert bad_first is None and bad_second is None
    assert len(calls) == 4, f"parsed {len(calls)} times; the None answer was not cached"


def test_repeated_gate_intent_answers_refine_identically():
    """Anchor: the memoized instance refines exactly as a fresh build would —
    same refusal for the same crossing, on every read."""
    from revl.mcp import session as mcp_session

    _clear_gate_cache(mcp_session)
    first = mcp_session._gate_intent("kernel.admission", {"size": 3})
    second = mcp_session._gate_intent("kernel.admission", {"size": 3})
    assert first == second
    within = mcp_session._gate_action("kernel.admission", {"size": 2})
    over = mcp_session._gate_action("kernel.admission", {"size": 9})
    assert refine(first, within) is None
    assert refine(second, within) is None
    r1 = refine(first, over)
    r2 = refine(second, over)
    assert r1 is not None and r2 is not None
    assert str(r1) == str(r2)

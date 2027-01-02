"""Issue #4459 — the bisect predicate sandbox: interpreted, never eval()'d.

`Timeline.bisect` used to evaluate the predicate with `eval()` over a
restricted `__builtins__` dict.  That restriction is trivially bypassable in
CPython through attribute access on literals — no builtin is needed — and the
predicate arrives from an MCP tool annotated `readOnlyHint: True`
(`revl_replay_bisect`), so the escape was arbitrary command execution.  The
predicate is now interpreted by a whitelist evaluator
(`replay._eval_predicate`): every node type outside the inspect-view
expression language is refused.

These tests pin the definition of done:

  * the issue's escape chains — attribute access on literals reaching
    `__subclasses__`, a comprehension over it, a lambda call, an f-string
    carrying an attribute chain, plain attribute access — are REFUSED with
    `ReplayError`;
  * the documented predicate shapes still work: aggregate calls, `.get`
    chains on dict rows, generator expressions, comparisons, constants;
  * a name outside the inspect view still fails as a `ReplayError` naming
    the predicate.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
BACKEND = ROOT / "backends" / "python"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import replay  # noqa: E402
from test_replay import _notes_timeline  # noqa: E402


# The issue's escape chains, restricted to enumeration-only payloads: each
# one EVALUATES WITHOUT ERROR on the unpatched base (which is what makes the
# test red there) and must be refused on the patched head.  Nothing here
# executes a command or reads a file even when the base runs it.
ESCAPE_PREDICATES = [
    # attribute chain on a literal — no builtin needed at all
    "len(().__class__.__bases__[0].__subclasses__()) > 0",
    # a comprehension over the same chain
    "[c for c in ().__class__.__bases__[0].__subclasses__()]",
    # a lambda call — no attribute access involved
    "(lambda: 1)()",
    # an f-string carrying an attribute chain
    "f'{().__class__}'",
    # plain attribute access on a literal
    "(1).real",
]


@pytest.mark.parametrize("predicate", ESCAPE_PREDICATES)
def test_escape_predicates_are_refused(predicate):
    _harness, timeline = _notes_timeline(4)
    with pytest.raises(replay.ReplayError, match="refused"):
        timeline.bisect(predicate)


def test_documented_predicate_shapes_still_work():
    _harness, timeline = _notes_timeline(8)
    # aggregate call over a view name (docs/replay.md)
    assert timeline.bisect("len(accumulated) >= 5")["flipped"] is True
    # .get chain on dict rows inside a generator expression
    target = [s for s in timeline.steps
              if (s.origin or {}).get("args") == ["k5", "5"]][0]
    report = timeline.bisect(
        "any((s.get('origin') or {}).get('args') == ['k5', '5'] "
        "for s in accumulated)")
    assert report["flipped"] is True
    assert report["found"] == target.index
    # comparison against a constant, and a constant that never flips
    assert timeline.bisect("at >= 0")["found"] == 0
    assert timeline.bisect("False")["flipped"] is False


def test_a_name_outside_the_inspect_view_still_fails():
    _harness, timeline = _notes_timeline(4)
    with pytest.raises(replay.ReplayError, match="predicate"):
        timeline.bisect("no_such_name_here")

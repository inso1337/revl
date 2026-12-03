"""Issue #3363: the installed document drops `types` entries the admitted
composition no longer reaches.

`plan(..., include_ir=True)["resultingIR"]` is what `revl apply` installs, so
it is the running manifest of the next admission. Its `types` carries the
running declarations under the candidate's own (the candidate's wins on a
shared name) — and an inherited entry that the resulting composition no
longer reaches (no surviving component's service signature or hand-off shape
names it, directly or through fields and cases) is dropped, so a record or a
variant does not stay after the last component or service that named it is
withdrawn.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.plan import plan  # noqa: E402

# `St` is named only by the withdrawn component's service; `Kept` is reached
# through the surviving service signature; `Outer`/`Inner` are reached only
# through the surviving component's hand-off shape (Inner nested in Outer's
# fields).
RUNNING_SRC = """
type St = { n: Int }
type Kept = { s: Str }
type Inner = { a: Int }
type Outer = { inner: Inner }
service Old { fn get() -> St }
service Keep { fn k() -> Kept }
component Old provides old: Old {
  provide old { fn get() = { n: 1 } }
}
component Keeper provides keep: Keep {
  handoff keep: Outer
  let m = effect Map.new() undo m.drop()
  provide keep { fn k() = { s: "x" } }
}
"""

ADD_ONLY = """
service New { fn ping() -> Int }
component New provides new: New {
  provide new { fn ping() = 1 }
}
"""

WITHDRAW_OLD = ADD_ONLY  # with replacing=("Old",)


def _running() -> dict:
    return compile_source(RUNNING_SRC)


def _resulting_types(candidate: str, *, replacing: tuple[str, ...] = ()) -> dict:
    running = _running()
    result = plan(source=candidate, manifest=running, replacing=replacing,
                  include_ir=True)
    assert result["admissible"] is True
    resulting = result["resultingIR"]
    assert "types" in resulting
    return resulting["types"]


def test_withdraw_drops_the_type_only_the_withdrawn_service_named():
    types = _resulting_types(WITHDRAW_OLD, replacing=("Old",))
    assert "St" not in types
    # still reached: through the surviving service signature, and through the
    # surviving component's hand-off shape (Inner nested in Outer's fields)
    assert "Kept" in types
    assert "Outer" in types
    assert "Inner" in types


def test_pure_addition_keeps_every_reached_running_type():
    types = _resulting_types(ADD_ONLY)
    assert {"St", "Kept", "Outer", "Inner"} <= set(types)


def test_candidate_declaration_wins_on_a_shared_name():
    candidate = """
type St = { s: Str }
service New { fn ping() -> St }
component New provides new: New {
  provide new { fn ping() = { s: "x" } }
}
"""
    types = _resulting_types(candidate, replacing=("Old",))
    # the candidate's own declaration wins and, being the candidate's own, is
    # kept even though nothing inherited named it anymore
    assert types["St"] == {"params": [], "kind": "record",
                           "fields": {"s": "Str"}}
    assert "Kept" in types and "Outer" in types and "Inner" in types


def test_unreached_leftover_entry_is_dropped():
    # a type the running composition declared but nothing ever named: it is a
    # leftover even on a pure addition
    running = compile_source(RUNNING_SRC + "\ntype Leftover = { x: Int }\n")
    result = plan(source=ADD_ONLY, manifest=running, include_ir=True)
    assert result["admissible"] is True
    types = result["resultingIR"]["types"]
    assert "Leftover" not in types
    assert "St" in types  # Old survives a pure addition

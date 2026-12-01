"""Turns admitted during one call are decided against each other (issue #3346).

A turn admitted through the in-language `admit` crossing from inside a live call
is queued and wired when that call returns. Each queued turn used to be decided
against the composition as it stood before ANY of them was wired, so two turns
admitted in one call were never checked against each other, and the session
manifest after the drain listed the base and the last turn only.

The verdict for the same pair of turns must not depend on whether they arrive in
one call or in two, and the session manifest must list every wired turn.

The runtime proofs need a live cordis composition (`sh backends/python/setup.sh`).
"""

import copy
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="queued admission is proven against a live cordis-py composition "
           "- install it with `sh backends/python/setup.sh`",
)

_BASE = """service Ops { fn ping() -> Int }
component Base provides ops: Ops { provide ops { fn ping() = 1 } }
service Drive {
  emission[admission] fn two(a: Str, b: Str, granted: Trusted[List[Str]]) -> Str
}
component Driver requires admission: Admission provides drive: Drive {
  provide drive {
    fn two(a, b, granted) {
      let r1 = emit admission.admit(a, granted)
      let r2 = emit admission.admit(b, granted)
      return r2
    }
  }
}
"""


def _turn(n, key=None, sig="x: Int", ret=1, name=None):
    key = key or f"turn{n}"
    name = name or f"T{n}"
    return (f"service Turn{n} {{ fn run({sig}) -> Int }}\n"
            f"component {name} provides {key}: Turn{n} "
            f"{{ provide {key} {{ fn run(x) = {ret} }} }}\n")


_SECOND_PROVIDER = (
    "service Turn1 { fn run(x: Int) -> Int }\n"
    "component T3 provides turn1: Turn1 { provide turn1 { fn run(x) = 0 } }\n")

_NEW_SIGNATURE = (
    "service Turn1 { fn run(x: Str) -> Int }\n"
    "service Turn3 { fn run(x: Int) -> Int }\n"
    "component T3 provides turn3: Turn3 { provide turn3 { fn run(x) = 1 } }\n")

_SAME_COMPONENT = (
    "service Turn3 { fn run(x: Int) -> Int }\n"
    "component T1 provides turn3: Turn3 { provide turn3 { fn run(x) = 1 } }\n")


def _session(tmp_path):
    from revl import compile_files
    from revl._paths import stdlib_root
    from revl.mcp.session import Session
    base = os.path.abspath(str(tmp_path / "base.rvl"))
    ir = compile_files([base, str(stdlib_root() / "admit.rvl")],
                       sources={base: _BASE})
    s = Session()
    s.load(copy.deepcopy(ir))
    return s


def _admit(s, source):
    verdict = json.loads(s.call("admission", "admit", [source, ["Ops"]])["result"])
    return verdict


def _names(doc):
    return [c["name"] for c in doc["components"]][3:]   # past Base, Driver, Admit


def _providers(s, key):
    return [c["name"] for c in s.ir["components"]
            if key in (c.get("provides") or {})]


def _start(tmp_path, one_call, first, second):
    s = _session(tmp_path)
    if one_call:
        s.call("drive", "two", [first, second, ["Ops"]])
    else:
        _admit(s, first)
        _admit(s, second)
    return s


def test_the_manifest_lists_every_turn_wired_in_one_call(tmp_path):
    s = _start(tmp_path, True, _turn(1), _turn(2))
    try:
        assert _names(s.ir) == ["T1", "T2"]
        assert _names(s.ir["manifest"]) == ["T1", "T2"]
    finally:
        s.unload()


@pytest.mark.parametrize("third", [_SECOND_PROVIDER, _NEW_SIGNATURE, _SAME_COMPONENT],
                         ids=["second-provider", "redeclared-service", "same-name"])
def test_a_later_admission_is_decided_the_same_after_one_call_or_two(tmp_path, third):
    verdicts = []
    for one_call in (False, True):
        s = _start(tmp_path, one_call, _turn(1), _turn(2))
        try:
            v = _admit(s, third)
            verdicts.append((v["admitted"], _providers(s, "turn1")))
        finally:
            s.unload()
    assert verdicts[0] == verdicts[1]
    assert verdicts[0][0] is False


def test_two_turns_in_one_call_cannot_both_provide_a_key(tmp_path):
    s = _start(tmp_path, True, _turn(1), _turn(2, key="turn1"))
    try:
        assert _providers(s, "turn1") == ["T1"]
        assert _names(s.ir) == ["T1"]
        assert _names(s.ir["manifest"]) == ["T1"]
    finally:
        s.unload()


def test_two_turns_in_one_call_cannot_disagree_on_a_service(tmp_path):
    second = "service Turn1 { fn run(x: Str) -> Int }\n" + _turn(2)
    s = _start(tmp_path, True, _turn(1), second)
    try:
        assert _names(s.ir) == ["T1"]
    finally:
        s.unload()


def test_two_turns_in_one_call_cannot_share_a_component_name(tmp_path):
    s = _start(tmp_path, True, _turn(1), _turn(2, name="T1"))
    try:
        assert _names(s.ir) == ["T1"]
        assert s.call("turn1", "run", [5])["result"] == 1
    finally:
        s.unload()


def test_independent_turns_in_one_call_are_both_wired_and_callable(tmp_path):
    s = _start(tmp_path, True, _turn(1, ret=7), _turn(2, ret=8))
    try:
        assert s.call("turn1", "run", [0])["result"] == 7
        assert s.call("turn2", "run", [0])["result"] == 8
    finally:
        s.unload()

"""Removing a key a component inserted lets go of both undo records
(issue #3304, the python runtime).

WHAT WAS WRONG. `effect m.insert(k, v) undo m.remove(k)` and a later
`effect m.remove(k) undo m.insert(k, was)` each kept a record on the component's
frame until it unloaded. The `remove` also ended the run in which repeated
inserts share one record. A component that files one value per piece of work and
takes it out again kept two records, and the value, for every piece of work.

WHAT HOLDS NOW. When the `remove` leaves the key absent, and the key was absent
just before the frame's kept `insert`, replaying the two would take the key from
absent to absent. Both are released without running, with the journal entries
the `insert` opened. A `remove` that found no value wrote nothing, and keeps no
record.

WHAT IS KEPT. Any other method-body effect between the two may read the map when
it replays, so it ends the run and both records stay. A key that held a value
before the `insert` keeps the record that restores it. A `remove` whose restored
value has to be computed is adopted plainly.

Every executed test drives a live cordis-py composition; without the pinned
`cordis` fork they SKIP, and a skip is not a pass.
"""

from __future__ import annotations

import gc
import importlib.util
import sys
import weakref
from pathlib import Path

import pytest

from revl.compiler import compile_source

ROOT = Path(__file__).resolve().parents[1]

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the records are cordis effects on a live composition; install "
           "the pinned fork with `sh backends/python/setup.sh`")

WORK = """service Log { fn note(line: Str) }
service Work {
  fn begin(k: Str, v: Str)
  fn over(k: Str, v: Str)
  fn end(k: Str)
  fn finish(k: Str)
  fn computed(k: Str)
  fn plain(k: Str, v: Str)
  fn mark(k: Str)
  fn get(k: Str) -> Str
}
component Desk provides work: Work requires log: Log {
  handoff work: Map[Str, Str]
  let m = effect Map.new() undo m.drop()
  provide work {
    fn begin(k, v) { effect m.insert(k, v) undo m.remove(k) }
    fn over(k, v) {
      let was = m.get(k)
      effect m.insert(k, v)
      undo match was { Some(p) => m.insert(k, p), None => m.remove(k) }
    }
    fn end(k) {
      let was = m.get(k) ?? ""
      effect m.remove(k) undo m.insert(k, was)
    }
    fn finish(k) {
      let was = m.get(k)
      effect m.remove(k) undo m.insert(k, was ?? "")
    }
    fn computed(k) {
      let was = m.get(k) ?? ""
      effect m.remove(k) undo m.insert(k, was.concat(""))
    }
    fn plain(k, v) = m.insert(k, v)
    fn mark(k) { effect log.note("mark") undo log.note(m.get(k) ?? "absent") }
    fn get(k) = m.get(k) ?? "absent"
  }
}
component Lines provides log: Log {
  let lines = effect Map.new() undo lines.drop()
  provide log { fn note(line) = lines.insert(line, "") }
}
"""

#: A consumer whose bracket calls the methods of the component that owns the map.
CLIENT = WORK + """service Job {
  fn go(k: Str)
  fn stop(k: Str)
}
component Client provides job: Job requires work: Work {
  provide job {
    fn go(k) { effect work.begin(k, "c") undo work.end(k) }
    fn stop(k) { effect work.end(k) undo work.begin(k, "c") }
  }
}
"""


class _Desk:
    """A loaded session, the frame that owns the map, and what every host map
    held when it was released (the state the teardown left)."""

    def __init__(self, source: str = WORK, **load) -> None:
        from revl.mcp.session import Session  # noqa: PLC0415
        self.ir = compile_source(source, "c.rvl")
        self.session = Session()
        self.session.load(self.ir, **load)
        self.runtime = sys.modules["runtime"]
        self.drops: list = []

    @property
    def frame(self):
        driver = self.session._driver
        return driver.runtime._frame_for_ctx(driver.fibers["Desk"].ctx)

    @property
    def map(self):
        return next(o for o in gc.get_objects()
                    if type(o) is self.runtime.Map and o._owner is self.frame)

    def __call__(self, method: str, *args, key: str = "work"):
        return self.session.call(key, method, list(args))["result"]

    def cycles(self, n: int, keys, end: str = "end") -> None:
        for i in range(n):
            k = keys(i)
            self("begin", k, "v")
            self(end, k)


@pytest.fixture
def desk(monkeypatch):
    def load(source: str = WORK, **kwargs) -> _Desk:
        made = _Desk(source, **kwargs)
        original = made.runtime.Map.drop

        def drop(self):
            made.drops.append(dict(self.data))
            return original(self)

        monkeypatch.setattr(made.runtime.Map, "drop", drop)
        return made
    return load


def _faults(report: dict) -> list:
    return [r["error"]["message"] for r in report["compensationResidue"] or []]


def _fiber_effects() -> int:
    from cordis.fiber import FiberEffect  # noqa: PLC0415
    gc.collect()
    return sum(1 for o in gc.get_objects() if type(o) is FiberEffect)


# -- the bound ---------------------------------------------------------------

@needs_cordis
@pytest.mark.parametrize("keys, end", [
    (lambda i: "k", "end"), (lambda i: f"k{i}", "finish"),
], ids=["one-key", "a-new-key-each-time"])
def test_thousands_of_insert_and_remove_cycles_hold_nothing(desk, keys, end):
    d = desk()
    d.cycles(10, keys, end)
    frame, owned = d.frame, d.map
    records, effects = len(frame._adopted), _fiber_effects()
    d.cycles(2000, keys, end)
    assert (len(frame._adopted), _fiber_effects()) == (records, effects)
    assert records == 0
    assert len(frame._journal) == len(owned._journaled) == 0
    report = d.session.unload()
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_the_removed_value_is_freed(desk):
    class Value(str):
        """A `Str` that a weak reference can watch."""

    d = desk()
    value = Value("payload")
    seen = weakref.ref(value)
    d.session.call("work", "begin", ["k", value], raw=True)
    del value
    gc.collect()
    assert seen() is not None      # the map holds it
    d.session.call("work", "end", ["k"], raw=True)
    gc.collect()
    assert seen() is None


@needs_cordis
def test_overlapping_work_holds_one_record_per_key_in_flight(desk):
    """Removed in another order than inserted, from the middle first."""
    d = desk()
    for k in "abcd":
        d("begin", k, k)
    assert len(d.frame._adopted) == 4
    for left, k in ((3, "b"), (2, "a"), (1, "d"), (0, "c")):
        d("end", k)
        assert len(d.frame._adopted) == left
    d("begin", "a", "again")
    assert len(d.frame._adopted) == 1
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True and _faults(report) == []


# -- what is kept ------------------------------------------------------------

@needs_cordis
def test_an_effect_between_the_two_keeps_both_and_replays_in_order(desk):
    """`mark` registered while the key held "v", and its undo reads the key. It
    must find "v" there, so the `remove` is undone before it."""
    d = desk()
    d("begin", "k", "v")
    d("mark", "k")
    d("end", "k")
    assert len(d.frame._adopted) == 3
    d.session.unload()
    assert d.drops == [{}, {"mark": "", "v": ""}]


@needs_cordis
def test_an_effect_before_the_two_finds_what_it_registered_against(desk):
    d = desk()
    d("mark", "k")
    d("begin", "k", "v")
    d("end", "k")
    assert len(d.frame._adopted) == 1
    d.session.unload()
    assert d.drops == [{}, {"mark": "", "absent": ""}]


@needs_cordis
def test_a_key_that_held_a_value_is_restored(desk):
    d = desk()
    d("plain", "k", "before")
    d("over", "k", "v")
    for _ in range(50):
        d("end", "k")
        d("over", "k", "w")
    d("end", "k")
    assert d("get", "k") == "absent"
    assert len(d.frame._adopted) == 1      # the one that restores "before"
    report = d.session.unload()
    assert d.drops[0] == {"k": "before"}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_an_insert_over_a_value_it_cannot_restore_is_still_reported(desk):
    d = desk()
    d("plain", "k", "before")
    d("begin", "k", "v")
    d("end", "k")
    [message] = _faults(d.session.unload())
    assert "key 'k' held 'before' before the first bracketed `insert`" in message


@needs_cordis
def test_a_remove_of_a_value_no_effect_inserted_is_undone(desk):
    d = desk()
    d("plain", "k", "before")
    d("end", "k")
    assert len(d.frame._adopted) == 1
    d("begin", "k", "v")                   # joins the run the `remove` opened
    assert len(d.frame._adopted) == 1
    report = d.session.unload()
    assert d.drops[0] == {"k": "before"}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_a_restored_value_that_is_computed_is_adopted_plainly(desk):
    d = desk()
    d("begin", "k", "v")
    d("computed", "k")
    assert len(d.frame._adopted) == 2
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True


# -- a remove that found nothing ---------------------------------------------

@needs_cordis
@pytest.mark.parametrize("calls", [
    ["end"], ["finish"], ["begin", "end", "end"], ["begin", "end", "finish"],
], ids="-".join)
def test_a_remove_that_found_nothing_is_not_undone(desk, calls):
    d = desk()
    for method in calls:
        d(method, "k", *(["v"] if method == "begin" else []))
    assert len(d.frame._adopted) == 0
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_a_write_no_effect_made_after_the_two_is_left_alone(desk):
    d = desk()
    d("begin", "k", "v")
    d("end", "k")
    d("plain", "k", "kept")
    report = d.session.unload()
    assert d.drops[0] == {"k": "kept"}
    assert report["noResidue"] is True and _faults(report) == []


# -- abort, swap, undo, E-Stop, a recorded timeline ---------------------------

@needs_cordis
def test_an_abort_replays_what_is_left(desk):
    d = desk()
    d.cycles(20, lambda i: f"k{i}")
    d("begin", "live", "v")
    assert len(d.frame._adopted) == 1
    report = d.session.abort()
    assert d.drops[0] == {}
    assert not report.get("compensationResidue")


@needs_cordis
def test_a_swap_carries_the_live_keys_and_restores_each_generation(desk):
    d = desk()
    d.cycles(20, lambda i: f"k{i}")
    d("begin", "live", "v")
    said = d.session.swap(d.ir, agent_authored=False)
    assert not said["compensationResidue"]
    assert {} in d.drops
    assert d("get", "live") == "v" and d("get", "k3") == "absent"
    del d.drops[:]
    d("over", "live", "w")                 # held "v" when this generation began
    d("end", "live")
    d.cycles(20, lambda i: f"k{i}")
    assert len(d.frame._adopted) == 1
    report = d.session.unload()
    assert {"live": "v"} in d.drops
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_an_undo_to_the_earlier_generation(desk):
    d = desk(origin={"source": WORK})
    d("begin", "live", "v")
    d.session.swap(d.ir, origin={"source": WORK}, agent_authored=False)
    d.cycles(20, lambda i: f"k{i}")
    d.session.undo()
    assert d("get", "k3") == "absent"
    d.cycles(20, lambda i: f"k{i}")
    assert len(d.frame._adopted) == 0
    report = d.session.unload()
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_an_estop_owes_only_what_is_left(desk):
    d = desk()
    d.cycles(5, lambda i: f"k{i}")
    d("begin", "live", "v")
    frame = d.frame
    try:
        d.session.estop("halt", operator="op")
        d.session.unload()                 # runs no undo, and lists what is owed
        owed = [r["method"] for r in frame.estop_residue]
        assert owed.count("remove") == 1 and owed.count("insert") == 0, owed
    finally:
        d.runtime.clear_estop()


@needs_cordis
def test_a_recorded_timeline_keeps_every_step(desk):
    d = desk(record=True)
    d.cycles(3, lambda i: "k")
    assert len(d.frame._adopted) == 6
    report = d.session.unload()
    assert d.drops[0] == {} and report["noResidue"] is True


# -- a consumer's bracket around the owner's methods --------------------------

@needs_cordis
@pytest.mark.parametrize("calls", [
    [("job", "go")], [("job", "go"), ("job", "stop")],
    [("job", "go"), ("work", "end")],
    [("job", "go"), ("work", "end"), ("job", "go")],
], ids=lambda calls: "-".join(m for _k, m in calls))
def test_a_consumers_bracket_is_judged_as_before(desk, calls):
    d = desk(CLIENT)
    for key, method in calls:
        d(method, "k", key=key)
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True and _faults(report) == []


# -- the emitted form --------------------------------------------------------

def _method_source(source: str, method: str) -> str:
    spec = importlib.util.spec_from_file_location(
        "revl_3304_withdraw_emit_py", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    text = module.emit(compile_source(source, "c.rvl"))
    return text.split(f"def {method}(self", 1)[1].split("\n        def ", 1)[0]


@pytest.mark.parametrize("method, adopt", [
    ("end", "adopt_remove(m, "), ("finish", "adopt_remove(m, "),
    ("computed", "adopt("), ("mark", "adopt("), ("begin", "adopt_bracket("),
    ("over", "adopt_bracket("),
])
def test_the_emitter_marks_only_a_remove_that_restores_a_named_value(method, adopt):
    assert f"_revl_frame.{adopt}_revl_ctx.effect(" in _method_source(WORK, method)


def test_a_services_own_remove_is_adopted_plainly():
    """`remove` and `insert` on a requirement are service calls, not the frame's
    own map."""
    text = _method_source("""service Kv {
  fn insert(k: Str, v: Str)
  fn remove(k: Str)
}
service Use { fn drop_it(k: Str, v: Str) }
component User provides job: Use requires kv: Kv {
  provide job {
    fn drop_it(k, v) { effect kv.remove(k) undo kv.insert(k, v) }
  }
}
""", "drop_it")
    assert "_revl_frame.adopt(_revl_ctx.effect(" in text

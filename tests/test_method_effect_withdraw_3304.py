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

import asyncio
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

WORK = """extern pure fn boom(v: Str) -> Str = @py { raise RuntimeError("boom") }
service Log {
  fn note(line: Str)
  fn fetch(k: Str) -> Str
}
service Work {
  fn begin(k: Str, v: Str)
  fn over(k: Str, v: Str)
  fn end(k: Str)
  fn finish(k: Str)
  fn computed(k: Str)
  fn plain(k: Str, v: Str)
  fn move(a: Str, b: Str)
  fn claim(k: Str, v: Str) -> Bool
  fn alias(k: Str)
  fn fetched(k: Str) -> Bool
  fn broken(k: Str) -> Bool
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
    fn move(a, b) {
      let from = m.get(a) ?? ""
      let was = m.get(b)
      effect m.remove(a) undo m.insert(a, from)
      effect m.insert(b, from)
      undo match was { Some(p) => m.insert(b, p), None => m.remove(b) }
    }
    fn claim(k, v) {
      let ok = effect m.insert_if_absent(k, v) undo m.remove(k)
      return ok
    }
    fn alias(k) {
      let was = m.get(k.concat(""))
      let from = was ?? ""
      effect m.remove(k) undo m.insert(k, from)
      effect m.insert(k.concat(""), from)
      undo match was { Some(p) => m.insert(k.concat(""), p), None => m.remove(k.concat("")) }
    }
    fn broken(k) {
      let ok = effect m.insert_if_absent(k, boom(k)) undo m.remove(k)
      return ok
    }
    fn fetched(k) {
      let ok = effect m.insert_if_absent(k, log.fetch(k)) undo m.remove(k)
      return ok
    }
    fn mark(k) { effect log.note("mark") undo log.note(m.get(k) ?? "absent") }
    fn get(k) = m.get(k) ?? "absent"
  }
}
component Lines provides log: Log {
  let lines = effect Map.new() undo lines.drop()
  let seen = effect Map.new() undo seen.drop()
  provide log {
    fn note(line) = lines.insert(line, "")
    fn fetch(k) {
      let x = seen.insert(k, "")
      return k
    }
  }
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
    assert d.drops == [{}, {}, {"mark": "", "v": ""}]


@needs_cordis
def test_an_effect_before_the_two_finds_what_it_registered_against(desk):
    d = desk()
    d("mark", "k")
    d("begin", "k", "v")
    d("end", "k")
    assert len(d.frame._adopted) == 1
    d.session.unload()
    assert d.drops == [{}, {}, {"mark": "", "absent": ""}]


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
    ["end"], ["finish"], ["computed"], ["begin", "end", "computed"],
    ["begin", "end", "end"], ["begin", "end", "finish"],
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


# -- a restore whose read is out of date by the time of the write -------------

@needs_cordis
@pytest.mark.parametrize("target, after", [
    ("k", []), ("j", []), ("k", [("end", "k")]), ("k", [("begin", "k", "x")]),
])
def test_a_restore_read_before_the_remove_puts_nothing_back(desk, target, after):
    """`move(k, k)` reads what `k` holds as the target's old value, takes `k` out
    and writes it again. The write found the key absent, so its undo must leave
    it absent; the `insert` that used to see to that has been let go."""
    d = desk()
    d("begin", "k", "v")
    d("move", "k", target)
    assert d("get", target) == "v"
    for method, *args in after:
        d(method, *args)
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True and _faults(report) == []


SLOW = """extern emission async fn pause(ms: Int) -> Unit = @py {
  import asyncio
  await asyncio.sleep(ms / 1000)
}
service Work {
  fn begin(k: Str, v: Str)
  fn end(k: Str)
  emission async fn over(k: Str, v: Str)
}
component Desk provides work: Work {
  let m = effect Map.new() undo m.drop()
  provide work {
    fn begin(k, v) { effect m.insert(k, v) undo m.remove(k) }
    fn end(k) {
      let was = m.get(k) ?? ""
      effect m.remove(k) undo m.insert(k, was)
    }
    async fn over(k, v) {
      let was = m.get(k)
      emit pause(20)
      effect m.insert(k, v)
      undo match was { Some(p) => m.insert(k, p), None => m.remove(k) }
    }
  }
}
"""


@needs_cordis
def test_a_restore_on_a_computed_key_read_before_the_remove_puts_nothing_back(desk):
    d = desk()
    d("begin", "k", "v")
    d("alias", "k")
    assert d.map.data == {"k": "v"}
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
@pytest.mark.parametrize("ends", [0, 1])
def test_a_restore_whose_key_went_while_it_awaited_puts_nothing_back(desk, ends):
    d = desk(SLOW)
    d("begin", "k", "v")
    work = d.session._driver._namespace()["work"]

    async def overlap():
        slow = asyncio.ensure_future(work.over("k", "w"))
        await asyncio.sleep(0)          # it has read "v" and awaits
        work.end("k")
        await slow

    d.session._run(overlap())
    assert d.map.data == {"k": "w"}
    for _ in range(ends):
        d("end", "k")
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_a_stale_restore_names_the_effect_it_stands_for(desk):
    d = desk()
    d("begin", "k", "v")
    d("move", "k", "k")
    (record,) = d.frame._adopted
    assert record._meta.get("label").startswith("Desk.work.move#")


# -- an `insert_if_absent` after the two --------------------------------------

@needs_cordis
@pytest.mark.parametrize("calls", [
    ["claim", "end"], ["begin", "end", "claim"], ["begin", "end", "claim", "end"],
    ["begin", "end", "claim", "begin"], ["begin", "end", "claim", "over"],
    ["claim", "claim", "end"], ["begin", "claim", "end"],
], ids="-".join)
def test_a_claim_is_judged_against_the_key_being_absent(desk, calls):
    d = desk()
    for method in calls:
        d(method, "k", *([] if method == "end" else [method]))
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_a_claim_that_lost_leaves_no_journal_entry(desk):
    d = desk()
    d("plain", "k", "kept")
    assert d("claim", "k", "w") is False
    assert d.frame._journal == {} and d.map._journaled == {}
    report = d.session.unload()
    assert d.drops[0] == {"k": "kept"}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_a_write_made_for_the_claimed_value_is_not_the_claims(desk):
    """`fetch` files a value in another component's map. It ran before the claim,
    so the claim does not answer for it."""
    d = desk()
    assert d("fetched", "k") is True
    report = d.session.unload()
    assert d.drops[0] == {}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_a_claim_that_raises_closes_its_journal(desk, monkeypatch):
    d = desk()
    m = d.map

    def broken(key, value):
        raise ValueError("no claim")

    before = d.runtime._JOURNAL.get()
    monkeypatch.setattr(m, "insert_if_absent", broken, raising=False)
    with pytest.raises(ValueError, match="no claim"):
        d.frame.claim(m, "k", "v")
    assert d.frame._open_journal is None
    assert d.runtime._JOURNAL.get() == before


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


@needs_cordis
def test_a_plain_write_after_a_consumers_pair_is_left_alone(desk):
    """The consumer's bracket ran around the owner's `insert`. The owner lets go
    of the pair all the same, and judges the key by nothing of it."""
    d = desk(CLIENT)
    d("go", "k", key="job")
    d("end", "k")
    d("plain", "k", "kept")
    assert d.map._journaled == {}
    report = d.session.unload()
    assert d.drops[0] == {"k": "kept"}
    assert report["noResidue"] is True and _faults(report) == []


@needs_cordis
def test_a_claim_whose_value_raises_leaves_the_next_bracket_alone(desk):
    d = desk(CLIENT)
    with pytest.raises(Exception, match="boom"):
        d("broken", "z")
    d("go", "k", key="job")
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
    ("end", "adopt_remove(m, True, "),
    ("finish", "adopt_remove(m, True, "), ("computed", "adopt_remove(m, False, "), ("mark", "adopt("), ("begin", "adopt_bracket("),
    ("over", "adopt_restore(was, True, "),
    ("alias", "adopt_restore(was, False, "),
])
def test_the_emitter_marks_only_a_remove_that_restores_a_named_value(method, adopt):
    assert f"_revl_frame.{adopt}_revl_ctx.effect(" in _method_source(WORK, method)


def test_the_emitter_hands_over_the_map_a_claim_writes():
    text = _method_source(WORK, "claim")
    assert "lambda: _revl_frame.claim(m, k, v), " in text, text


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

"""The self-host fixpoint, measured file by file against a forward-only ledger.

A compiler that is its own seed has to reproduce itself: built from its own
output, it must write that same output again. This file measures how far each
self-host source is from that, on the two seed tiers (py and rust), and holds
the answer in `tests/fixtures/selfhost_fixpoint.json`.

The stages:

    stage 0   the reference compiles `selfhost/compile.rvl` (the driver) to
              python. That build is the stage-0 compiler. It is the only
              reference-built piece, and the only host the whole driver builds
              on today (the reference refuses the driver on rust).
    stage 1   the stage-0 compiler compiles every `selfhost/*.rvl` to tier T
              through `compile_to_at`.
    stage 2   the stage-1 output of the driver on T, built, compiles every
              `selfhost/*.rvl` to T again.

Per file and tier the measured state is one of, in order:

    unmeasured                the cell is not decided: its source was added
                              with `--add`, or a stage passed the per-cell
                              cpu budget before it answered
    refused:<TAG>             stage 1 refused the file (`REFUSED|<TAG>|...`)
    stage1-differs            stage 1 emitted bytes the reference does not emit
                              (other bytes, or the reference refuses the file)
    stage1-equals-reference   stage 1 emitted the reference's bytes
    fixpoint                  and stage 2 emitted those same bytes again

`fixpoint` needs a stage-1 compiler, so no cell can reach it before the driver's
own cell on that tier leaves `refused`. On rust the stage-1 compiler would be a
cargo build; that runner is not written, and `_require_stage2_runner` fails by
name the day the driver's rust cell emits, rather than leaving the column
capped.

The ledger is forward-only: a recomputed state has to equal the recorded one,
and a recorded state may not move to an earlier one than the base branch holds.

One command runs every stage over the whole tree, one worker process per cpu,
and prints the wall and cpu time of each stage:

    python3 tests/test_selfhost_fixpoint.py            # measure and compare
    python3 tests/test_selfhost_fixpoint.py --write    # measure and record
    python3 tests/test_selfhost_fixpoint.py --write lexer.rvl   # some rows
    python3 tests/test_selfhost_fixpoint.py --add      # new sources, unmeasured

`--budget-s N` (default 120) is the cpu budget of one cell and stage; a cell
that passes it is written `unmeasured`, never guessed, unless the ledger
already holds a measured state for it, which `--write` keeps and lists. `--add`
records a row of `unmeasured` cells for each source the ledger lacks (or the
ones named) and drops the rows of sources that are gone, without measuring
anything: it is what a change that adds, deletes or renames a `selfhost/*.rvl`
file runs.

That walk is cpu-hours today (a refused cell lowers its whole `use` closure
before it refuses), so the suite does not repeat all of it:
`test_the_emitting_rows_recompute_to_the_ledger` runs the same stages over the
rows that hold a state past `refused`, the ones a regression could move back,
and carries the slow marker. The other tests here are cheap: the ledger covers
every source, no state moved backward, and the classification itself is
exercised over constructed compilers.
"""

from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

_LEDGER_PATH = "tests/fixtures/selfhost_fixpoint.json"
LEDGER = ROOT / _LEDGER_PATH
SCHEMA = 1
DRIVER = "compile.rvl"
TIERS = ("py", "rust")
BUDGET_S = 120.0
NO_BASE_ENV = "REVL_FIXPOINT_NO_BASE"

UNMEASURED = "unmeasured"
REFUSED = "refused:"
DIFFERS = "stage1-differs"
EQUALS = "stage1-equals-reference"
FIXPOINT = "fixpoint"
_ORDER = (DIFFERS, EQUALS, FIXPOINT)


# ------------------------------------------------------------ the pure half

def rank(state: str) -> int:
    """Where a state sits in the forward order; every refusal is rank 0, and
    any measured state is forward of `unmeasured`."""
    if state == UNMEASURED:
        return -1
    if state.startswith(REFUSED) and len(state) > len(REFUSED):
        return 0
    if state in _ORDER:
        return _ORDER.index(state) + 1
    raise ValueError(f"not a fixpoint state: {state!r}")


def refusal_state(out: str) -> str | None:
    """The `refused:<TAG>` state of a driver verdict, or None for emitted source."""
    if out.startswith("UNKNOWN_TIER|"):
        return REFUSED + "UNKNOWN_TIER"
    if out.startswith("REFUSED|"):
        return REFUSED + out.split("|", 2)[1]
    return None


def backward_moves(before: dict, after: dict, known=None) -> list[str]:
    """Every cell of `before` that `after` dropped or holds at an earlier state.

    With `known`, the names of the sources that exist now, a row of `before`
    whose source is gone is not a move: a deleted or renamed source takes its
    row with it."""
    moved = []
    for name in sorted(before):
        if known is not None and name not in known:
            continue
        for tier in sorted(before[name]):
            was = before[name][tier]
            now = after.get(name, {}).get(tier)
            if now is None:
                moved.append(f"{name}::{tier}: {was} -> (no longer recorded)")
            elif rank(now) < rank(was):
                moved.append(f"{name}::{tier}: {was} -> {now}")
    return moved


def measure(names, tiers, stage0, reference, build):
    """`{name: {tier: state}}` for the given compilers.

    `stage0(name, tier)` is the stage-0 compiler's verdict for a source;
    `reference(name, tier)` the reference's bytes, or None where it refuses;
    `build(tier, source)` turns the driver's stage-1 output into the stage-1
    compiler, a callable with stage0's signature. A compiler answers None for
    a cell it did not decide within its budget.

    The driver's own stage-1 cell is asked for whether or not the driver is
    among `names`: it is what says whether a second stage exists, so a
    measurement of some rows decides them as a measurement of all would. A
    cell is `unmeasured` exactly when a verdict its state rests on is None.
    """
    states: dict = {name: {} for name in names}
    for tier in tiers:
        driver = stage0(DRIVER, tier)
        again = None
        if driver is not None and refusal_state(driver) is None:
            again = build(tier, driver)
        for name in names:
            out = driver if name == DRIVER else stage0(name, tier)
            if out is None:
                state = UNMEASURED
            elif refusal_state(out) is not None:
                state = refusal_state(out)
            elif out != reference(name, tier):
                state = DIFFERS
            elif driver is None:
                state = UNMEASURED
            elif again is None:
                state = EQUALS
            else:
                second = again(name, tier)
                state = (UNMEASURED if second is None
                         else FIXPOINT if second == out else EQUALS)
            states[name][tier] = state
    return states


def written(recorded: dict, measured: dict) -> tuple[dict, list[str]]:
    """What `--write` records: `measured` over `recorded`, and the cells kept.

    A cell this run left `unmeasured` (it passed the budget, or the driver's
    cell did) does not replace a measured state the ledger already holds: the
    run learned nothing about it. Those cells keep the recorded state and are
    returned by name, so the caller can say so."""
    out = {name: dict(row) for name, row in recorded.items()}
    kept = []
    for name in sorted(measured):
        for tier, state in measured[name].items():
            was = recorded.get(name, {}).get(tier)
            if state == UNMEASURED and was not in (None, UNMEASURED):
                kept.append(f"{name}::{tier}: {was}")
            else:
                out.setdefault(name, {})[tier] = state
    return out, kept


def added(recorded: dict, names, known) -> dict:
    """`recorded` with an all-`unmeasured` row for each of `names` it lacks,
    and without the rows of sources that are no longer in `known`."""
    out = {name: row for name, row in recorded.items() if name in known}
    for name in names:
        out.setdefault(name, {tier: UNMEASURED for tier in TIERS})
    return out


# ------------------------------------------------------- the measured tree

def sources() -> list[str]:
    return sorted(p.name for p in (ROOT / "selfhost").glob("*.rvl"))


def load(path: Path | None = None) -> dict:
    return json.loads((path or LEDGER).read_text(encoding="utf-8"))


def render(states: dict) -> str:
    data = {"schema": SCHEMA, "driver": DRIVER, "tiers": list(TIERS),
            "states": {name: states[name] for name in sorted(states)}}
    return json.dumps(data, indent=1) + "\n"


class _Clock:
    """Wall and cpu seconds per named stage, summed over its calls."""

    def __init__(self):
        self.spent: dict = {}

    def add(self, stage, wall, cpu):
        took = self.spent.setdefault(stage, [0.0, 0.0])
        took[0] += wall
        took[1] += cpu

    def run(self, stage, fn, *args):
        wall, cpu = time.perf_counter(), time.process_time()
        try:
            return fn(*args)
        finally:
            self.add(stage, time.perf_counter() - wall,
                     time.process_time() - cpu)

    def lines(self) -> list[str]:
        return [f"{stage:<22}"
                + (f" wall {wall:8.1f}s" if wall else " " * 15)
                + (f"  cpu {cpu:8.1f}s" if cpu else "")
                for stage, (wall, cpu) in self.spent.items()]


def _emitter(tier: str):
    """The reference emitter of a tier, through the loader the line-coverage
    oracle already has (`tools/selfhost_line_coverage.py::load_reference`)."""
    if "tool" not in _WORKER:
        spec = importlib.util.spec_from_file_location(
            "selfhost_line_coverage_tool",
            ROOT / "tools" / "selfhost_line_coverage.py")
        tool = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = tool
        spec.loader.exec_module(tool)
        _WORKER["tool"] = tool
    return _WORKER["tool"].load_reference(tier).emit


def _exec_driver(source: str, label: str):
    """Build a py emission of the driver: exec it under the lazy `runtime` stub
    every self-host harness uses (the pure driver functions never touch it) and
    return its `compile_to_at` as a `(name, tier)` compiler."""
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(source, label, "exec"), namespace)  # noqa: S102
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    compile_to_at = namespace["compile_to_at"]

    def compiler(name: str, tier: str) -> str:
        path = ROOT / "selfhost" / name
        # The cwd-relative spelling, as the reference stamps a document's name.
        return compile_to_at(path.read_text(encoding="utf-8"), tier,
                             os.path.relpath(path))
    return compiler


_WORKER: dict = {}
_DEEP_FRAMES = 1_000_000
_DEEP_STACK = 512 * 1024 * 1024


class _OverBudget(BaseException):
    """Raised inside a cell's thread once the cell has passed its cpu budget."""


def _deep(fn, *args, budget: float | None = None):
    """`fn(*args)` on a thread with a large stack and python's recursion limit
    raised. The py build of the driver descends with the size of its input: at
    the default limit it raises RecursionError on its own source.

    With a `budget`, in cpu seconds of this process, the call is abandoned
    once it has spent that much: `_OverBudget` is raised inside the thread."""
    box: dict = {}

    def run():
        try:
            box["value"] = fn(*args)
        except BaseException as exc:  # noqa: BLE001, re-raised on the caller
            box["error"] = exc

    previous = sys.getrecursionlimit()
    stack = threading.stack_size(_DEEP_STACK)
    sys.setrecursionlimit(max(previous, _DEEP_FRAMES))
    try:
        thread = threading.Thread(target=run)
        start = time.process_time()
        thread.start()
        while thread.is_alive():
            thread.join(0.2)
            spent = time.process_time() - start
            if budget is not None and spent > budget and "value" not in box:
                ctypes.pythonapi.PyThreadState_SetAsyncExc(
                    ctypes.c_ulong(thread.ident), ctypes.py_object(_OverBudget))
    finally:
        sys.setrecursionlimit(previous)
        threading.stack_size(stack)
    if "value" in box:
        return box["value"]
    raise box.get("error") or _OverBudget()


def _worker_build(source_file: str, label: str, budget) -> None:
    _WORKER["budget"] = budget
    _WORKER["compiler"] = _exec_driver(
        Path(source_file).read_text(encoding="utf-8"), label)


def _worker_cell(cell):
    name, tier = cell
    cpu = time.process_time()
    try:
        out = _deep(_WORKER["compiler"], name, tier, budget=_WORKER["budget"])
    except _OverBudget:
        out = None
    return name, tier, out, time.process_time() - cpu


def _verdicts(driver_source: str, label: str, cells, jobs: int, budget, clock,
              stage):
    """`{(name, tier): verdict}` from one built driver, over a process pool:
    a cell lowers its whole `use` closure before it answers, which is minutes
    of cpu for the larger sources, and the cells are independent. A verdict is
    None for a cell that passed `budget` cpu seconds."""
    out: dict = {}
    wall = time.perf_counter()
    with tempfile.TemporaryDirectory() as scratch:
        built = Path(scratch) / label
        built.write_text(driver_source, encoding="utf-8")
        with ProcessPoolExecutor(max_workers=max(1, min(jobs, len(cells))),
                                 initializer=_worker_build,
                                 initargs=(str(built), label, budget)) as pool:
            # Largest sources first, so the long cells start at once.
            order = sorted(cells, reverse=True, key=lambda cell: (
                (ROOT / "selfhost" / cell[0]).stat().st_size, cell))
            for name, tier, verdict, cpu in pool.map(_worker_cell, order):
                out[(name, tier)] = verdict
                clock.add(f"{stage} {tier}", 0.0, cpu)
    clock.add(f"{stage} (all tiers)", time.perf_counter() - wall, 0.0)
    return out


def _require_stage2_runner(tier: str) -> None:
    """Stage 2 builds the driver's stage-1 output. On py that is an exec; any
    other tier fails here by name, so its column cannot sit capped unnoticed."""
    if tier != "py":
        raise AssertionError(
            f"the driver's stage-1 output now emits on {tier}, and stage 2 on "
            "that tier needs a runner this test does not have yet: build the "
            "emitted crate with cargo, run it over each selfhost source, and "
            "compare")


def _reference_driver() -> str:
    """Stage 0: the reference's py emission of the driver."""
    from revl import compile_files  # noqa: PLC0415

    return _emitter("py")(compile_files([str(ROOT / "selfhost" / DRIVER)]))


def measure_tree(names=None, jobs: int = 1, budget: float | None = None,
                 report=print) -> dict:
    """Run stage 0, 1 and 2 over `names` (every source by default) on both
    tiers; `report` gets the per-stage timing lines. The driver's stage-1 cell
    is always among the cells run. `budget` is the cpu seconds one cell may
    spend in one stage before it is left `unmeasured`; None is no budget."""
    from revl import compile_files  # noqa: PLC0415

    names = sources() if names is None else sorted(names)
    clock = _Clock()
    emit = {tier: _emitter(tier) for tier in TIERS}
    irs: dict = {}

    def reference(name: str, tier: str):
        try:
            if name not in irs:
                irs[name] = compile_files([str(ROOT / "selfhost" / name)])
            return emit[tier](irs[name])
        except Exception:  # noqa: BLE001, a reference refusal is the datum
            return None

    stage0 = clock.run("stage0 build", _reference_driver)
    stage1 = _verdicts(stage0, "selfhost_stage0_compile.py",
                       [(name, tier) for name in sorted({*names, DRIVER})
                        for tier in TIERS], jobs, budget, clock, "stage1")

    def build(tier: str, source: str):
        _require_stage2_runner(tier)
        stage2 = _verdicts(source, "selfhost_stage1_compile.py",
                           [(name, tier) for name in names], jobs, budget,
                           clock, "stage2")
        return lambda name, t: stage2[(name, t)]

    states = measure(
        names, TIERS, lambda name, tier: stage1[(name, tier)],
        lambda name, tier: clock.run("reference", reference, name, tier),
        build)
    for line in clock.lines():
        report(line)
    return states


def _base_ledger() -> tuple[dict | None, str]:
    """The ledger at the merge base with origin/main, or (None, why not).
    The base is None as well when origin/main itself does not resolve."""
    def git(*args):
        done = subprocess.run(["git", "-C", str(ROOT), *args],
                              capture_output=True, text=True, check=False)
        return done.stdout.strip() if done.returncode == 0 else ""
    base = git("merge-base", "origin/main", "HEAD") or git(
        "rev-parse", "--verify", "origin/main^{commit}")
    if not base:
        return None, ""
    text = git("show", f"{base}:{_LEDGER_PATH}")
    if not text:
        return None, base
    return json.loads(text)["states"], base


# ------------------------------------------------------------------- tests

def _fake(table):
    return lambda name, tier: table[name]


def test_a_refusal_is_named_by_its_tag():
    assert refusal_state("REFUSED|LINK|`m.rvl` declares `functions`") == "refused:LINK"
    assert refusal_state("REFUSED|BAD|expected a top-level declaration") == "refused:BAD"
    assert refusal_state("UNKNOWN_TIER|dotnet") == "refused:UNKNOWN_TIER"
    assert refusal_state('"""Generated by the revl cordis-py backend') is None


def test_the_states_are_ordered_and_nothing_else_is_a_state():
    assert rank(UNMEASURED) < rank("refused:LINK") == rank("refused:BAD") == 0
    assert rank(DIFFERS) < rank(EQUALS) < rank(FIXPOINT)
    for bad in ("", "refused:", "ok", "Fixpoint"):
        with pytest.raises(ValueError):
            rank(bad)


def test_a_compiler_that_reproduces_itself_is_a_fixpoint():
    out = {DRIVER: "driver bytes", "a.rvl": "a bytes"}
    built = []

    def build(tier, source):
        built.append((tier, source))
        return _fake(out)

    states = measure([DRIVER, "a.rvl"], ["py"], _fake(out), _fake(out), build)
    assert states == {DRIVER: {"py": FIXPOINT}, "a.rvl": {"py": FIXPOINT}}
    # The stage-1 compiler is built from the driver's own stage-1 output.
    assert built == [("py", "driver bytes")]


def test_a_second_stage_that_writes_other_bytes_is_not_a_fixpoint():
    out = {DRIVER: "driver bytes", "a.rvl": "a bytes"}
    drifted = {DRIVER: "driver bytes", "a.rvl": "a bytes, reordered"}
    states = measure([DRIVER, "a.rvl"], ["py"], _fake(out), _fake(out),
                     lambda tier, source: _fake(drifted))
    assert states == {DRIVER: {"py": FIXPOINT}, "a.rvl": {"py": EQUALS}}


def test_a_refused_driver_leaves_no_second_stage_to_run():
    out = {DRIVER: "REFUSED|LINK|no", "a.rvl": "a bytes", "b.rvl": "b bytes",
           "c.rvl": "REFUSED|BAD|no"}
    reference = {DRIVER: "driver bytes", "a.rvl": "a bytes", "b.rvl": None,
                 "c.rvl": "c bytes"}

    def build(tier, source):
        raise AssertionError("no driver was emitted, so nothing can be built")

    states = measure(sorted(out), ["py"], _fake(out), _fake(reference), build)
    assert states == {DRIVER: {"py": "refused:LINK"}, "a.rvl": {"py": EQUALS},
                      "b.rvl": {"py": DIFFERS}, "c.rvl": {"py": "refused:BAD"}}


def test_a_second_stage_refusal_is_not_a_fixpoint():
    out = {DRIVER: "driver bytes", "a.rvl": "a bytes"}
    refuses = {DRIVER: "driver bytes", "a.rvl": "REFUSED|LINK|no"}
    states = measure([DRIVER, "a.rvl"], ["py"], _fake(out), _fake(out),
                     lambda tier, source: _fake(refuses))
    assert states["a.rvl"] == {"py": EQUALS}


def test_a_measurement_of_some_rows_still_asks_the_driver():
    """`--write lexer.rvl` must decide the row as a whole-tree run would: the
    second stage exists whenever the driver emits, named or not."""
    out = {DRIVER: "driver bytes", "a.rvl": "a bytes"}
    states = measure(["a.rvl"], ["py"], _fake(out), _fake(out),
                     lambda tier, source: _fake(out))
    assert states == {"a.rvl": {"py": FIXPOINT}}


def test_a_cell_that_was_not_decided_is_unmeasured_and_nothing_else_is():
    reference = {DRIVER: "driver bytes", "a.rvl": "a bytes", "b.rvl": "b bytes",
                 "c.rvl": "c bytes", "d.rvl": "d bytes"}
    names = sorted(reference)
    # Stage 1 passed its budget on one cell: only that cell is undecided.
    out = {**reference, "a.rvl": None, "c.rvl": "REFUSED|LINK|no"}
    states = measure(names, ["py"], _fake(out), _fake(reference),
                     lambda tier, source: _fake(reference))
    assert states["a.rvl"] == {"py": UNMEASURED}
    assert states["b.rvl"] == {"py": FIXPOINT}
    assert states["c.rvl"] == {"py": "refused:LINK"}
    # Stage 2 passed its budget on one cell.
    second = {**reference, "b.rvl": None}
    states = measure(names, ["py"], _fake(reference), _fake(reference),
                     lambda tier, source: _fake(second))
    assert states["b.rvl"] == {"py": UNMEASURED}
    assert states["d.rvl"] == {"py": FIXPOINT}
    # The driver's own cell passed its budget: whether a second stage exists
    # is unknown, so a cell that equals the reference is undecided, while a
    # refusal and a difference are decided by stage 1 alone.
    out = {**reference, DRIVER: None, "c.rvl": "REFUSED|BAD|no", "d.rvl": "x"}

    def build(tier, source):
        raise AssertionError("an undecided driver builds nothing")

    states = measure(names, ["py"], _fake(out), _fake(reference), build)
    assert states == {DRIVER: {"py": UNMEASURED}, "a.rvl": {"py": UNMEASURED},
                      "b.rvl": {"py": UNMEASURED},
                      "c.rvl": {"py": "refused:BAD"}, "d.rvl": {"py": DIFFERS}}


def test_a_call_past_its_cpu_budget_is_abandoned():
    def spin():
        while True:
            pass

    with pytest.raises(_OverBudget):
        _deep(spin, budget=0.2)
    assert _deep(lambda value: value + 1, 1, budget=60.0) == 2
    assert _deep(lambda: "no budget") == "no budget"
    with pytest.raises(KeyError):
        _deep(lambda: {}["missing"])


def test_add_records_unmeasured_rows_and_measures_nothing():
    recorded = {"a.rvl": {"py": EQUALS, "rust": "refused:LINK"},
                "gone.rvl": {"py": FIXPOINT, "rust": FIXPOINT}}
    after = added(recorded, ["a.rvl", "new.rvl"], {"a.rvl", "new.rvl"})
    assert after == {"a.rvl": {"py": EQUALS, "rust": "refused:LINK"},
                     "new.rvl": {"py": UNMEASURED, "rust": UNMEASURED}}
    assert backward_moves({"a.rvl": recorded["a.rvl"]}, after) == []


def test_a_tier_without_a_second_stage_runner_fails_by_name():
    with pytest.raises(AssertionError, match="needs a runner"):
        _require_stage2_runner("rust")
    _require_stage2_runner("py")


def test_backward_moves_are_found_and_forward_ones_are_not():
    before = {"a.rvl": {"py": EQUALS, "rust": "refused:LINK"},
              "b.rvl": {"py": FIXPOINT}}
    assert backward_moves(before, before) == []
    forward = {"a.rvl": {"py": FIXPOINT, "rust": "refused:BAD"},
               "b.rvl": {"py": FIXPOINT}, "new.rvl": {"py": "refused:LINK"}}
    assert backward_moves(before, forward) == []
    back = {"a.rvl": {"py": DIFFERS, "rust": "refused:LINK"}}
    assert backward_moves(before, back) == [
        "a.rvl::py: stage1-equals-reference -> stage1-differs",
        "b.rvl::py: fixpoint -> (no longer recorded)"]


def test_the_ledger_records_every_source_on_both_tiers():
    ledger = load()
    assert ledger["schema"] == SCHEMA
    assert ledger["driver"] == DRIVER
    assert ledger["tiers"] == list(TIERS)
    lacks = sorted(set(sources()) - set(ledger["states"]))
    stale = sorted(set(ledger["states"]) - set(sources()))
    assert not lacks and not stale, (
        f"the fixpoint ledger lacks {lacks or 'nothing'} and still records "
        f"{stale or 'nothing'}. `python3 tests/test_selfhost_fixpoint.py "
        "--add` brings the rows in line with selfhost/*.rvl without measuring "
        "(a new source starts `unmeasured`); `--write NAME` measures a row")
    for name, row in ledger["states"].items():
        assert sorted(row) == sorted(TIERS), name
        for tier, state in row.items():
            rank(state)
            # Stage 2 is run by the driver's own stage-1 output on that tier.
            if state == FIXPOINT:
                assert rank(ledger["states"][DRIVER][tier]) > 0, (name, tier)
    assert render(ledger["states"]) == LEDGER.read_text(encoding="utf-8")


def _moved_backward(before: dict) -> list[str]:
    """The forward-only rule against `before`, for the sources that exist."""
    return backward_moves(before, load()["states"], set(sources()))


def test_write_keeps_a_measured_cell_the_run_did_not_decide():
    recorded = {"a.rvl": {"py": EQUALS, "rust": "refused:LINK"},
                "b.rvl": {"py": UNMEASURED, "rust": UNMEASURED},
                "c.rvl": {"py": FIXPOINT, "rust": DIFFERS}}
    # This run passed its budget on a.rvl::py and on both cells of b.rvl,
    # decided a.rvl::rust afresh, and measured a row the ledger did not hold.
    measured = {"a.rvl": {"py": UNMEASURED, "rust": "refused:BAD"},
                "b.rvl": {"py": UNMEASURED, "rust": "refused:LINK"},
                "new.rvl": {"py": UNMEASURED, "rust": DIFFERS}}
    after, kept = written(recorded, measured)
    assert after == {"a.rvl": {"py": EQUALS, "rust": "refused:BAD"},
                     "b.rvl": {"py": UNMEASURED, "rust": "refused:LINK"},
                     "c.rvl": {"py": FIXPOINT, "rust": DIFFERS},
                     "new.rvl": {"py": UNMEASURED, "rust": DIFFERS}}
    assert kept == ["a.rvl::py: stage1-equals-reference"]
    assert backward_moves(recorded, after) == []
    # The rule it replaces: the plain overlay moved a.rvl::py backward.
    assert backward_moves(recorded, {**recorded, **measured}) == [
        "a.rvl::py: stage1-equals-reference -> unmeasured"]
    assert recorded["a.rvl"] == {"py": EQUALS, "rust": "refused:LINK"}


def test_a_removed_source_takes_its_row_and_the_suite_still_passes(
        tmp_path, monkeypatch, capsys):
    """Delete (or rename away) a source, run `--add`: the row goes, the
    coverage test passes, and the forward-only rule does not call it a move."""
    this = sys.modules[__name__]
    recorded = load()["states"]
    gone = "lexer.rvl"
    assert rank(recorded[gone]["py"]) > 0, "pick a row with a measured state"
    remaining = [name for name in sources() if name != gone]
    ledger = tmp_path / "selfhost_fixpoint.json"
    ledger.write_text(render(recorded), encoding="utf-8")
    monkeypatch.setattr(this, "LEDGER", ledger)
    monkeypatch.setattr(this, "sources", lambda: list(remaining))
    # Before `--add`, the coverage test names the stale row and the command.
    with pytest.raises(AssertionError, match=r"still records \['lexer.rvl'\]"):
        test_the_ledger_records_every_source_on_both_tiers()
    assert main(["--add"]) == 0
    assert "dropped ['lexer.rvl']" in capsys.readouterr().out
    assert sorted(load()["states"]) == remaining
    test_the_ledger_records_every_source_on_both_tiers()
    assert _moved_backward(recorded) == []
    # Without the exemption the dropped row reads as two backward moves.
    assert len(backward_moves(recorded, load()["states"])) == len(TIERS)


def test_no_recorded_state_moved_backward_from_the_base():
    before, base = _base_ledger()
    if not base:
        if os.environ.get(NO_BASE_ENV) == "1":
            pytest.skip(f"origin/main does not resolve, and {NO_BASE_ENV}=1")
        pytest.fail(
            "origin/main does not resolve in this checkout, so the forward-only "
            "rule of the fixpoint ledger cannot be checked. Fetch it (`git "
            f"fetch origin main`), or set {NO_BASE_ENV}=1 to skip this check "
            "where no base exists")
    if before is None:
        pytest.skip(f"no ledger at the base {base[:12]}")
    moved = _moved_backward(before)
    assert not moved, (
        f"the fixpoint ledger is forward-only, and against {base[:12]} these "
        "cells moved backward:\n  " + "\n  ".join(moved))


def _emitting(states: dict) -> list[str]:
    """The sources with a cell past `refused`: the rows whose bytes are compared."""
    return sorted(name for name, row in states.items()
                  if any(rank(state) > 0 for state in row.values()))


@pytest.mark.slow
def test_the_emitting_rows_recompute_to_the_ledger():
    """Stage 0, 1 and 2 again, over every row that holds a state past
    `refused`: the cells a regression could move backward, with no cpu budget.
    The refused rows are re-measured by the whole-tree command in this file's
    header, which is cpu-hours rather than minutes while a refusal costs a full
    lowering of the source's `use` closure."""
    recorded = load()["states"]
    names = _emitting(recorded)
    measured = measure_tree(names, jobs=os.cpu_count() or 1)
    drift = [f"{name}::{tier}: recorded {recorded[name][tier]}, "
             f"measured {measured[name][tier]}"
             for name in names for tier in TIERS
             if recorded[name][tier] != measured[name][tier]]
    assert not drift, (
        "the self-host fixpoint ledger is stale. A forward move is recorded "
        "with `python3 tests/test_selfhost_fixpoint.py --write`; a backward "
        "one is a regression to fix:\n  " + "\n  ".join(drift))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true",
                        help="record the measured states in the ledger")
    parser.add_argument("--add", nargs="*", metavar="SOURCE", default=None,
                        help="record `unmeasured` rows for these sources (every "
                             "source the ledger lacks when none is named) and "
                             "drop the rows of removed ones; measures nothing")
    parser.add_argument("--budget-s", type=float, default=BUDGET_S,
                        help="cpu seconds one cell may spend in one stage "
                             "before it is left `unmeasured` (default: "
                             f"{BUDGET_S:.0f}; 0 for no budget)")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1,
                        help="worker processes (default: one per cpu)")
    parser.add_argument("names", nargs="*", metavar="SOURCE",
                        help="measure only these selfhost sources (default: "
                             "every one)")
    args = parser.parse_args(argv)
    unknown = sorted({*args.names, *(args.add or [])} - set(sources()))
    if unknown:
        parser.error("not a selfhost source: " + ", ".join(unknown))
    if args.add is not None:
        if args.write or args.names:
            parser.error("--add measures nothing: give it alone")
        recorded = load()["states"] if LEDGER.exists() else {}
        after = added(recorded, args.add or sources(), set(sources()))
        LEDGER.write_text(render(after), encoding="utf-8")
        print(f"wrote {_LEDGER_PATH}: "
              f"added {sorted(set(after) - set(recorded)) or 'nothing'}, "
              f"dropped {sorted(set(recorded) - set(after)) or 'nothing'}")
        return 0
    states = measure_tree(args.names or None, jobs=args.jobs,
                          budget=args.budget_s or None)
    for name in sorted(states):
        print(f"{name:<22}" + "".join(f" {t}={states[name][t]:<26}" for t in TIERS))
    over = [f"{name}::{tier}" for name in sorted(states) for tier in TIERS
            if states[name][tier] == UNMEASURED]
    if over:
        print(f"not decided within {args.budget_s:.0f} cpu-seconds a cell "
              "(see --budget-s): " + ", ".join(over))
    # Read after the walk, which is long: the ledger may have moved meanwhile.
    recorded = load()["states"] if LEDGER.exists() else {}
    if args.write:
        after, kept = written(recorded, states)
        if kept:
            print("kept the recorded state of the cells this run did not "
                  "decide:\n  " + "\n  ".join(kept))
        LEDGER.write_text(render(added(after, [], set(sources()))),
                          encoding="utf-8")
        print(f"wrote {_LEDGER_PATH}")
        return 0
    drift = [f"{name}::{tier}: recorded {recorded.get(name, {}).get(tier)}, "
             f"measured {states[name][tier]}"
             for name in sorted(states) for tier in TIERS
             if states[name][tier] != UNMEASURED
             and recorded.get(name, {}).get(tier) != states[name][tier]]
    if drift:
        print("the measured states differ from the ledger; see --write:\n  "
              + "\n  ".join(drift))
        return 1
    print("every decided cell equals the ledger")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

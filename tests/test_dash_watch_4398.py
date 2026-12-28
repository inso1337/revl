"""Issue #4398 (PERF-49): `revl dash --watch` rebuilds only on change.

`Dashboard.snapshot()` rebuilt the O(IR) model on every call and `render()`
repainted on every tick, while the `--watch` loop reprinted byte-identical
frames at up to 10 Hz from inputs it had read once — so the watch could not
reflect any change either, despite its help promising to «re-read the
sources». The fix caches the model and the rendered frame against the current
sources, re-reads the file inputs when their (mtime, size) moves, and
reprints only when the frame changed.

What is pinned here:

* `snapshot()` rebuilds only when an input changed, and `render()` repaints
  only when the model changed (counted through monkeypatched builders);
* `update()` pushes re-read sources, an equal value costs no rebuild, and an
  unknown source name is refused;
* the CLI watch loop re-reads a changed trace file, reflects it in the next
  frame, and skips the frames that would be byte-identical.
"""

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from revl import dash, why_runtime  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESH = os.path.join(ROOT, "tests", "fixtures", "query_mesh.rvl")


def _event(seq: int) -> dict:
    if seq == 0:
        return why_runtime.make_event(
            0, 1, why_runtime.LOAD, "Journal", "LOADING -> ACTIVE",
            why_runtime.cause_boot())
    return why_runtime.make_event(
        seq, 1, why_runtime.WITHDRAW, "Journal", "ACTIVE -> DISPOSED",
        why_runtime.cause_trigger("operator withdrew it"))


@pytest.fixture(scope="module")
def mesh():
    from revl.compiler import compile_files  # noqa: PLC0415
    return compile_files([MESH])


def test_snapshot_rebuilds_only_when_an_input_changes(mesh, monkeypatch):
    builds = []
    real_build = dash.build_model

    def counting(ir, **kwargs):
        builds.append(1)
        return real_build(ir, **kwargs)

    monkeypatch.setattr(dash, "build_model", counting)
    board = dash.Dashboard(mesh)
    first = board.snapshot()
    second = board.snapshot()
    assert len(builds) == 1, "an unchanged input must not rebuild the model"
    assert first is second

    events = [_event(0)]
    board.update(trace=events)
    third = board.snapshot()
    assert len(builds) == 2
    assert third is not first
    assert third["mode"] == dash.MODE_RECORDED
    assert [e["seq"] for e in third["trace"]["events"]] == [0]

    # pushing an equal value (a re-read that parsed the same bytes) is free
    board.update(trace=list(events))
    board.snapshot()
    assert len(builds) == 2

    board.update(trace=events + [_event(1)])
    fourth = board.snapshot()
    assert len(builds) == 3
    assert [e["seq"] for e in fourth["trace"]["events"]] == [0, 1]


def test_render_repaints_only_when_the_model_changes(mesh, monkeypatch):
    paints = []
    real_render = dash.render_model

    def counting(model, *, color=False):
        paints.append(color)
        return real_render(model, color=color)

    monkeypatch.setattr(dash, "render_model", counting)
    board = dash.Dashboard(mesh)
    first = board.render()
    second = board.render()
    assert len(paints) == 1, "an unchanged model must not be repainted"
    assert first == second

    board.render(color=True)
    assert len(paints) == 2, "a different color is a different frame"

    board.update(trace=[_event(0)])
    changed = board.render()
    assert len(paints) == 3
    assert changed != first


def test_update_refuses_an_unknown_source(mesh):
    board = dash.Dashboard(mesh)
    with pytest.raises(TypeError, match="unknown dash source"):
        board.update(nonsense=1)


def test_watch_rereads_changed_inputs_and_skips_identical_frames(
        tmp_path, monkeypatch, capsys):
    from revl.__main__ import main  # noqa: PLC0415

    trace_path = tmp_path / "run.jsonl"
    events = [_event(0)]
    why_runtime.write_trace(events, str(trace_path))

    ticks = {"n": 0}

    def scripted_sleep(seconds):
        ticks["n"] += 1
        if ticks["n"] == 1:
            # the recorded run grew between two ticks
            why_runtime.write_trace(events + [_event(1)], str(trace_path))
        elif ticks["n"] >= 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", scripted_sleep)
    rc = main(["dash", MESH, "--trace", str(trace_path), "--watch",
               "--interval", "0.05", "--no-color"])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("revl dash") == 2, (
        "a tick over unchanged inputs must not reprint a byte-identical "
        f"frame; got {out.count('revl dash')} frames")
    assert "seq 1" in out, (
        "the watch must reflect the trace event appended between ticks")

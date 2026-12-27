"""Issue #4403 (PERF-54): federation health probes overlap, and the generation
lock is held for the protocol, not the teardown.

`run_health_probes` ran each declared probe as a serial blocking subprocess
wait (default 30 s each) while the exclusive generation lock was held across
the whole window, and participant teardown also ran inside the lock. The fix
spawns every declared probe up front so they overlap as OS processes, reaps
them in order with each deadline counted from that probe's own spawn, and runs
participant teardown after the generation lock releases.

The probe window itself deliberately stays INSIDE the lock:
`deploy.settle_stranded` reads a held lock as "this apply is still running,
its decision is not final", and releasing the lock there would let a
concurrent settle roll back participants the conductor is about to approve.

What is pinned here:

* declared probes overlap (every probe starts before any ends) instead of
  queueing behind each other's blocking wait;
* probe rows keep the sorted composition order and shape;
* participant teardown runs with the generation lock already released;
* the lock is still held across the probe window (the settle guard).
"""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from revl import deploy, federation_apply  # noqa: E402
from revl.federation_apply import (apply_federation_plan,  # noqa: E402
                                   load_federation_plan)

MARK_PROBE = """
import sys, time
log, tag = sys.argv[1], sys.argv[2]
def mark(kind):
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(kind + " " + tag + " " + repr(time.monotonic()) + "\\n")
mark("start")
time.sleep(1.5)
mark("end")
"""


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _plan(tmp_path, body, name="plan"):
    return _write(tmp_path / f"{name}.toml", body)


def test_declared_probes_overlap_instead_of_queueing(tmp_path):
    log = tmp_path / "marks.log"
    script = _write(tmp_path / "mark_probe.py", MARK_PROBE)
    plan = {"base": str(tmp_path),
            "compositions": {
                cid: {"health_probe": [sys.executable, str(script),
                                       str(log), cid]}
                for cid in ("alpha", "beta", "gamma")}}

    rows = federation_apply.run_health_probes(plan, timeout=30)

    assert [row["composition"] for row in rows] == ["alpha", "beta", "gamma"]
    assert all(row["ok"] and row["declared"] for row in rows)
    marks = [line.split() for line in
             log.read_text(encoding="utf-8").splitlines()]
    starts = [float(stamp) for kind, _tag, stamp in marks if kind == "start"]
    ends = [float(stamp) for kind, _tag, stamp in marks if kind == "end"]
    assert len(starts) == 3 and len(ends) == 3
    assert max(starts) < min(ends), (
        "the probes queued behind each other's blocking wait instead of "
        f"overlapping: starts={starts} ends={ends}")


def _single_composition_plan(tmp_path, probe=None):
    _write(tmp_path / "alpha.revl", "component Alpha { }\n")
    probe_line = (f'health_probe = ["{sys.executable}", "probe.py"]\n'
                  if probe else "")
    if probe:
        _write(tmp_path / "probe.py", probe)
    return _plan(tmp_path, f"""
federation = "t"
generation = 1

[compositions.alpha]
source = "alpha.revl"
{probe_line}""")


def test_participant_teardown_runs_outside_the_generation_lock(
        tmp_path, monkeypatch):
    plan_path = _single_composition_plan(tmp_path)
    state = tmp_path / "state" / "1"
    held_at_stop: list = []
    real_stop = deploy.ProcessParticipant.stop

    def stop(self):
        with federation_apply._generation_lock(state) as held:
            held_at_stop.append(held)
        return real_stop(self)

    monkeypatch.setattr(deploy.ProcessParticipant, "stop", stop)
    report = apply_federation_plan(load_federation_plan(plan_path),
                                   state_dir=state)
    assert report["verdict"] == deploy.DEPLOY_APPLIED, report
    assert held_at_stop, "no participant was torn down"
    assert all(held is True for held in held_at_stop), (
        "participant teardown ran while the generation lock was still held; "
        "it must run after the lock releases")


def test_the_lock_still_covers_the_probe_window(tmp_path, monkeypatch):
    plan_path = _single_composition_plan(
        tmp_path, probe="import time\ntime.sleep(0.5)\n")
    state = tmp_path / "state" / "1"
    seen: dict = {}
    real_probes = federation_apply.run_health_probes

    def probes(plan, **kwargs):
        with federation_apply._generation_lock(state) as held:
            seen["held"] = held
        return real_probes(plan, **kwargs)

    monkeypatch.setattr(federation_apply, "run_health_probes", probes)
    report = apply_federation_plan(load_federation_plan(plan_path),
                                   state_dir=state)
    assert report["verdict"] == deploy.DEPLOY_APPLIED, report
    assert seen.get("held") is False, (
        "the generation lock must still be held across the probe window: "
        "settle_stranded reads a held lock as 'the apply is still running, "
        "its decision is not final'")


def test_interrupt_during_startup_stops_already_started_probes(monkeypatch):
    first = {"process": Mock(), "out": Mock(), "err": Mock()}
    starts = 0
    stopped = []

    def start(argv, cwd, timeout):
        nonlocal starts
        starts += 1
        if starts == 2:
            raise KeyboardInterrupt
        return first, None

    monkeypatch.setattr(federation_apply, "_start_probe", start)
    monkeypatch.setattr(federation_apply, "_stop_group",
                        lambda process: stopped.append(process))
    plan = {"compositions": {
        "alpha": {"health_probe": ["alpha"]},
        "beta": {"health_probe": ["beta"]},
    }}

    with pytest.raises(KeyboardInterrupt):
        federation_apply.run_health_probes(plan)

    assert stopped == [first["process"]]
    first["out"].close.assert_called_once_with()
    first["err"].close.assert_called_once_with()


def test_interrupt_while_spawning_closes_capture_files(monkeypatch):
    out = Mock()
    err = Mock()
    monkeypatch.setattr(federation_apply.tempfile, "TemporaryFile",
                        Mock(side_effect=[out, err]))
    monkeypatch.setattr(federation_apply.subprocess, "Popen",
                        Mock(side_effect=KeyboardInterrupt))

    with pytest.raises(KeyboardInterrupt):
        federation_apply._start_probe(["probe"], ".", 1.0)

    out.close.assert_called_once_with()
    err.close.assert_called_once_with()

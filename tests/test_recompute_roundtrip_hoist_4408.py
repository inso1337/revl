"""Issue #4408 (PERF-59): the inverse round-trip runs once per --recompute
evaluation, not once per component.

`revl policy evaluate --recompute` maps the same full composition IR under
every component name (`recompute_ir[name] = ir`), and the per-component
producer ran `fault.roundtrip_dossier` on it each time — N identical
whole-composition round-trips, each executing the program, for N components.
The CLI now runs the dossier once and binds it into the producer, the same
way the gauntlet dossier arrives; direct callers of `recompute_component`
keep the old per-call behavior through the default sentinel.

These tests count the round-trip runs around a real two-component CLI
evaluation and pin that the report is unchanged.
"""

import contextlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import fault as fault_mod  # noqa: E402
from revl.__main__ import main  # noqa: E402

TWO = """
service Store { emission[db] fn put(key: Str, value: Str) }
component CsvReader requires store: Store {
  emit store.put("a", "b")
}
component CsvWriter requires store: Store {
  emit store.put("c", "d")
}
"""

POLICY = ("evidence-root: local\n"
          "component * requires evidence [inverse-roundtrip pass]\n")


def _run_cli(tmp_path, monkeypatch, source=TWO):
    prog = tmp_path / "prog.rvl"
    prog.write_text(source, encoding="utf-8")
    pol = tmp_path / "policy.txt"
    pol.write_text(POLICY, encoding="utf-8")
    out = tmp_path / "out.json"
    calls = []
    real = fault_mod.roundtrip_dossier

    def counting(ir, *args, **kwargs):
        calls.append(1)
        return real(ir, *args, **kwargs)

    monkeypatch.setattr(fault_mod, "roundtrip_dossier", counting)
    with open(out, "w", encoding="utf-8") as handle:
        with contextlib.redirect_stdout(handle):
            code = main(["policy", "evaluate", str(pol), str(prog),
                         "--json", "--recompute"])
    return code, json.loads(out.read_text(encoding="utf-8")), calls


def test_roundtrip_runs_once_per_evaluation_not_per_component(monkeypatch, tmp_path):
    """PERF-59: two components shared one full IR, so the unhoisted producer
    ran the whole-composition round-trip twice; the hoist runs it once."""
    code, report, calls = _run_cli(tmp_path, monkeypatch)
    assert code == 0
    assert report["recomputed"] is True
    assert len(report["components"]) == 2
    assert len(calls) == 1, f"round-trip ran {len(calls)} times for 2 components"


def test_both_components_grade_the_hoisted_dossier(monkeypatch, tmp_path):
    """Anchor: the hoisted dossier grades every component exactly as the
    per-component runs did — same facet, same standing, same verdict."""
    code, report, calls = _run_cli(tmp_path, monkeypatch)
    assert code == 0
    assert not report["refused"]
    for comp in report["components"]:
        clauses = comp["rules"][0]["clauses"]
        facet = next(c for c in clauses if c["facet"] == "inverse-roundtrip")
        assert facet["pass"] is True
        assert facet["standing"] == "recomputed"


def test_direct_producer_call_keeps_the_per_call_behavior(monkeypatch):
    """Anchor: a caller that does not hoist (the sentinel default) still gets
    the round-trip computed inside the producer, as before the fix."""
    from revl.compiler import compile_source
    from revl.evidence_recompute import recompute_component

    calls = []
    real = fault_mod.roundtrip_dossier

    def counting(ir, *args, **kwargs):
        calls.append(1)
        return real(ir, *args, **kwargs)

    monkeypatch.setattr(fault_mod, "roundtrip_dossier", counting)
    ir = compile_source(TWO)
    bundle, recomputed = recompute_component(ir, "CsvReader", None,
                                             gauntlet_dossier=None)
    assert "inverse-roundtrip" in recomputed
    assert len(calls) == 1
    bundle, recomputed = recompute_component(ir, "CsvWriter", None,
                                             gauntlet_dossier=None)
    assert len(calls) == 2  # unhoisted: once per call, as before

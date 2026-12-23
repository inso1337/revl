"""`revl evolve` runs the controller's preconditions itself (item 520).

The controller used to judge stage records its caller supplied. These tests
run the verb through `revl.__main__.main` and read what it wrote: the records
on disk are the command's own, and a record left beside them by anyone else is
never read.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.__main__ import main  # noqa: E402

INCUMBENT = """
service Model {
  emission[model.complete] fn complete(prompt: Str) -> Str
}

service Answer {
  emission fn ask(q: Str) -> Str
}

component Asker requires model: Model provides out: Answer {
  provide out {
    fn ask(q) {
BODY
      return q
    }
  }
}
"""

ONE = '      emit model.complete(q)'
TWO = ONE + '\n' + ONE

#: A sibling that reaches a service the incumbent never declared: the
#: candidate grants itself a capability.
NET_SIBLING = """
service Net {
  emission[net.fetch] fn fetch(url: Str) -> Str
}

component Fetcher requires net: Net {
}
"""

def write(path: Path, text: str) -> str:
    path.write_text(text, encoding="utf-8")
    return str(path)

def evolve(tmp_path, incumbent: str, candidate: str, *extra) -> tuple:
    out = tmp_path / "out"
    code = main(["evolve", write(tmp_path / "incumbent.rvl", incumbent),
                 "--candidate", write(tmp_path / "candidate.rvl", candidate),
                 "--profile", "safe-agent", "--fault", "trace:1",
                 "--out", str(out), *extra])
    report = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    return code, out, report

def stage(report: dict, name: str) -> dict:
    return next(s for s in report["verdict"]["stages"]
                if s["component"] == name)

def test_a_widening_candidate_is_refused_before_any_measurement(tmp_path):
    code, out, report = evolve(tmp_path, INCUMBENT.replace("BODY", ONE),
                               INCUMBENT.replace("BODY", TWO))
    verdict = report["verdict"]
    assert code == 2
    assert verdict["decision"] == "REFUSE"
    assert verdict["measurements_read"] is False
    assert stage(report, "authority")["code"] == "AUTHORITY_WIDENED"
    written = json.loads((out / "authority.json").read_text(encoding="utf-8"))
    assert written["verified"] is False and any(written["diff"].values())
    assert report["produced_by"] == "revl evolve"
    assert report["gate_config"]["candidate_supplied"] is False

def test_a_narrowing_candidate_leaves_the_records_it_produced(tmp_path):
    code, out, report = evolve(tmp_path, INCUMBENT.replace("BODY", TWO),
                               INCUMBENT.replace("BODY", ONE))
    for name in ("trigger", "propose", "admit", "authority", "attest"):
        assert (out / f"{name}.json").is_file(), name
    assert json.loads((out / "admit.json").read_text())["verified"] is True
    assert json.loads((out / "authority.json").read_text())["verified"] is True
    assert json.loads((out / "attest.json").read_text())["admitted"] is True
    # Every precondition passed; shadow has no record because it cannot run.
    assert report["verdict"]["decision"] == "REFUSE" and code == 2
    assert stage(report, "shadow")["code"] == "STAGE_SKIPPED"
    assert set(report["not_reached"]) == {"shadow", "canary", "observe"}

def test_a_caller_supplied_stage_record_is_ignored(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    forged = {"verified": True, "reason": "nothing moved", "diff": {},
              "evidence": ["trust me"]}
    (out / "authority.json").write_text(json.dumps(forged))
    (out / "shadow.json").write_text(json.dumps(forged))
    code, out, report = evolve(tmp_path, INCUMBENT.replace("BODY", ONE),
                               INCUMBENT.replace("BODY", TWO))
    assert code == 2 and report["verdict"]["measurements_read"] is False
    assert stage(report, "authority")["code"] == "AUTHORITY_WIDENED"
    written = json.loads((out / "authority.json").read_text(encoding="utf-8"))
    assert written["evidence"] != ["trust me"]

def test_a_candidate_that_grants_itself_a_capability_is_refused(tmp_path):
    code, _out, report = evolve(tmp_path, INCUMBENT.replace("BODY", ONE),
                                INCUMBENT.replace("BODY", ONE) + NET_SIBLING)
    assert code == 2
    assert report["verdict"]["measurements_read"] is False
    assert stage(report, "admit")["verdict"] == "failed"

def test_a_candidate_holding_the_admission_kernel_is_refused(tmp_path):
    kernel = "\nservice Admission {\n  emission fn admit(src: Str) -> Str\n}\n"
    code, _out, report = evolve(tmp_path,
                                INCUMBENT.replace("BODY", ONE) + kernel,
                                INCUMBENT.replace("BODY", ONE) + kernel)
    assert code == 2
    assert stage(report, "admit")["code"] == "FORBIDDEN_GRANT"

def test_evolve_decides_and_leaves_both_compositions_untouched(tmp_path):
    incumbent = INCUMBENT.replace("BODY", TWO)
    candidate = INCUMBENT.replace("BODY", ONE)
    _code, out, report = evolve(tmp_path, incumbent, candidate)
    assert (tmp_path / "incumbent.rvl").read_text(encoding="utf-8") == incumbent
    assert (tmp_path / "candidate.rvl").read_text(encoding="utf-8") == candidate
    assert report["verdict"]["decision"] != "PROMOTE"
    written = {p.name for p in tmp_path.iterdir()}
    assert written == {"incumbent.rvl", "candidate.rvl", "out"}

def test_an_unknown_profile_is_refused_before_anything_runs(tmp_path):
    import pytest  # noqa: PLC0415
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as raised:
        main(["evolve", write(tmp_path / "incumbent.rvl", INCUMBENT.replace("BODY", ONE)),
              "--candidate", write(tmp_path / "candidate.rvl", INCUMBENT.replace("BODY", ONE)),
              "--profile", "permissive", "--fault", "trace:1", "--out", str(out)])
    assert raised.value.code == 2
    assert not out.exists()

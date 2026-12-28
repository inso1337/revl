"""The whole-IR Composition index is built once per command, not per call
site (issue #4411, PERF-62).

`Composition(ir)` resolves the provider graph, the scopes and the boundary
facts of the whole IR, and it used to be rebuilt inside one command: the
erase report built it, then `realms_of` built it again back-to-back, then
`withdrawal` built it once more per realm member; the deploy-map audit view
built it twice because `plan_refusals` re-ran `participant_classes`. The
index is now threaded through as an optional argument, so each command builds
it once. The counts are pinned here, and the outputs are checked against the
standalone public calls so the threading cannot change what is served.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import erase_report  # noqa: E402
from revl import participant_classes as pc  # noqa: E402
from revl.cli import audit as cli_audit  # noqa: E402
from revl.compiler import compile_files, compile_source  # noqa: E402
from revl.deploy import _load_deploy_map  # noqa: E402
from revl.query import Composition, withdrawal  # noqa: E402

REALMS = ROOT / "tests" / "fixtures" / "erase_realms.rvl"

SOURCE = """\
service Ops { fn ping() -> Int }
component Gate provides ops: Ops {
  provide ops { fn ping() = 1 }
}
component Plain { }
"""


@pytest.fixture(scope="module")
def realms_ir():
    return compile_files([str(REALMS)])


@pytest.fixture
def counted(monkeypatch):
    """Count `Composition` builds (its __init__ is the expensive index)."""
    calls = {"n": 0}
    real_init = Composition.__init__

    def counting_init(self, ir):
        calls["n"] += 1
        real_init(self, ir)

    monkeypatch.setattr(Composition, "__init__", counting_init)
    return calls


def _deploy_map(tmp_path: Path) -> Path:
    path = tmp_path / "deploy.toml"
    path.write_text("[processes.gate]\ncomponents = [\"Gate\"]\n\n"
                    "[processes.plain]\ncomponents = [\"Plain\"]\n",
                    encoding="utf-8")
    return path


def test_build_report_builds_the_index_once(counted, realms_ir):
    """One build for the whole report: not one back-to-back for `realms_of`,
    and not one more per realm member through `withdrawal`."""
    counted["n"] = 0
    report = erase_report.build_report(realms_ir, "alpha", prove_residue=False)
    assert report["ok"] is True
    assert counted["n"] == 1, counted["n"]


def test_the_deploy_map_audit_view_builds_the_index_once(counted, tmp_path):
    """`plan_refusals` reuses the classes the view already derived instead of
    re-running `participant_classes`."""
    ir = compile_source(SOURCE, "app.rvl")
    counted["n"] = 0
    classes, refusals = cli_audit._participant_surface(str(_deploy_map(tmp_path)), ir)
    assert counted["n"] == 1, counted["n"]
    assert set(classes) == {"gate", "plain"}
    assert refusals == []


def test_withdrawal_reuses_a_passed_index(counted, realms_ir):
    index = Composition(realms_ir)
    counted["n"] = 0
    threaded = withdrawal(realms_ir, "AlphaApp", index)
    assert counted["n"] == 0, counted["n"]
    counted["n"] = 0
    standalone = withdrawal(realms_ir, "AlphaApp")
    assert counted["n"] == 1, counted["n"]
    assert threaded == standalone


def test_the_outputs_are_the_standalone_calls(counted, tmp_path):
    """Threading the index and the classes changes no verdict: the view's
    classes and refusals are exactly what the public calls give."""
    ir = compile_source(SOURCE, "app.rvl")
    path = _deploy_map(tmp_path)
    placement = _load_deploy_map(str(path))
    classes, refusals = cli_audit._participant_surface(str(path), ir)
    assert classes == pc.participant_classes(ir, placement)
    assert refusals == pc.plan_refusals(ir, placement)

    report = erase_report.build_report(compile_files([str(REALMS)]), "alpha",
                                       prove_residue=False)
    assert report["knownRealms"] == ["alpha", "beta"]
    assert report["ok"] is True
    survivors = json.dumps(report.get("othersUntouched") or report)
    assert "BetaApp" in survivors and "BetaSink" in survivors

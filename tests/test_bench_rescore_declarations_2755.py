"""The declaration column of bench/rescore.py (issue #2755).

rescore.py counts, per spec and across every attempt, the refusals whose code
is in the declaration family (G1, G4, G5, G8, G9) apart from every other
refusal, and reports a cell the compiler's own verified edit admitted as
autofix, not as a model success. bench/results/mock-declarations is the
committed, hand-written corpus it is checked against: 31-web-handler first
emits through a key its declaration does not name, 32-pipeline is sound at
the first attempt, 33-game-loop releases the wrong handle and is repaired by
autofix, 34-build-system first sends untrusted input to the shell, then makes
a type error, then is admitted. No model, no network."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench"))

import demand  # noqa: E402
import rescore  # noqa: E402

RUN = "mock-declarations"
CORPUS = rescore.RESULTS / RUN
PROGRAM_IDS = ["31-web-handler", "32-pipeline", "33-game-loop", "34-build-system"]


@pytest.fixture(scope="module")
def compiler():
    return rescore.load_compiler(ROOT)


@pytest.fixture(scope="module")
def cells(compiler):
    return {c["spec"]: c for c in rescore.declaration_cells(RUN, *compiler)}


def _declaration(cell):
    return [r for r in cell["refusals"] if r["family"] == "declaration"]


def test_the_family_is_g1_g4_g5_g8_g9():
    assert rescore.DECLARATION_CODES == {"G1", "G4", "G5", "G8", "G9"}
    assert rescore.refusal_family("G9") == "declaration"
    for code in ("T1", "G6", "SYNTAX", "REVL", "CRASH"):
        assert rescore.refusal_family(code) == "other"


def test_the_column_separates_a_sound_declaration_from_an_unsound_one(cells):
    # unsound: create_item is declared emission[store] and also emits audit
    web = cells["31-web-handler"]
    assert [(r["attempt"], r["code"], r["category"]) for r in _declaration(web)] \
        == [(1, "G4", "emission-capability")]
    assert web["admitted_at"] == 2 and web["by_autofix"] is False
    # sound: the pipeline's declaration matches what it reaches, first time
    pipe = cells["32-pipeline"]
    assert pipe["refusals"] == [] and pipe["admitted_at"] == 1


def test_untrusted_input_at_the_shell_is_a_declaration_and_a_type_error_is_not(cells):
    build = cells["34-build-system"]
    assert [(r["code"], r["family"]) for r in build["refusals"]] \
        == [("G9", "declaration"), ("T1", "other")]
    assert build["admitted_at"] == 3


def test_a_compiler_repaired_declaration_is_not_a_model_success(cells):
    game = cells["33-game-loop"]
    assert [(r["code"], r["category"]) for r in _declaration(game)] == [("G4", "inverse")]
    assert game["by_autofix"] is True and game["admitted_at"] == 1
    # the committed run marks that attempt autofixed, and the corpus keeps
    # the model's text and the patched file apart
    rows = [json.loads(line) for line in
            (CORPUS / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    final = next(r for r in rows if r.get("summary") and r["spec"] == "33-game-loop")
    assert final["green_by_autofix"] is True
    assert (CORPUS / "33-game-loop" / "v2" / "autofix-1.rvl").is_file()


def test_the_corpus_agrees_with_the_run_that_wrote_it(cells):
    assert sorted(cells) == PROGRAM_IDS
    rows = [json.loads(line) for line in
            (CORPUS / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    finals = {r["spec"]: r for r in rows if r.get("summary")}
    for spec, cell in cells.items():
        assert finals[spec]["green_at"] == cell["admitted_at"], spec
    # every attempt keeps the spec's services verbatim: the wrong declaration
    # is in what the fill reaches, not in a rewritten service
    specs = {s["id"]: s for s in json.loads(
        (rescore.BENCH / "specs.json").read_text(encoding="utf-8"))["specs"]}
    for path in CORPUS.glob("*/v2/attempt-*.rvl"):
        spec = path.parent.parent.name
        assert specs[spec]["services"].strip() in path.read_text(encoding="utf-8"), path


def test_rescore_prints_the_column_for_the_mock_corpus():
    out = subprocess.run([sys.executable, str(rescore.BENCH / "rescore.py"), "--run", RUN],
                         capture_output=True, text=True, timeout=300, check=True).stdout
    assert ("| spec | admitted | via autofix | mean retries "
            "| declaration refusals (G1/G4/G5/G8/G9) | other |") in out
    assert "| 31-web-handler | 1/1 | 0/1 | 1.0 | 1 (G4 emission-capability) | 0 |" in out
    assert "| 32-pipeline | 1/1 | 0/1 | 0.0 | 0 | 0 |" in out
    assert "| 33-game-loop | 0/1 | 1/1 | 0.0 | 1 (G4 inverse) | 0 |" in out
    assert "| 34-build-system | 1/1 | 0/1 | 2.0 | 1 (G9 taint-flow) | 1 |" in out


FIXTURES = {
    # an acquisition with no inverse
    "G4": "component C {\n  let m = effect Map.new()\n}\n",
    # a requirement the component never declared
    "G1": "component C {\n  effect ghost.poke() undo ghost.unpoke()\n}\n",
    # host code with no boundary class
    "G8": "extern fn now() -> Int\n",
    # a plain type mismatch
    "T1": "fn f() -> Int {\n  return \"x\"\n}\n",
}


@pytest.mark.parametrize("expected", sorted(FIXTURES))
def test_hand_written_refusals_land_in_their_family(expected, compiler, tmp_path):
    vdir = tmp_path / "spec" / "v2"
    vdir.mkdir(parents=True)
    path = vdir / "attempt-1.rvl"
    path.write_text(FIXTURES[expected], encoding="utf-8")
    cell = rescore.score_cell([path], {}, *compiler)
    assert cell["admitted_at"] is None
    [refusal] = cell["refusals"]
    assert refusal["code"] == expected
    assert refusal["family"] == ("other" if expected == "T1" else "declaration")


def test_demand_tags_refusals_with_the_same_family():
    _table, refusals = demand.mine_corpus([RUN], attempts="all", compiler_root=ROOT)
    assert {(r["code"], r["family"]) for r in refusals} == {
        ("G4", "declaration"), ("G9", "declaration"), ("T1", "other")}


def test_an_older_run_without_the_patched_file_falls_back_to_the_recorded_row(
        compiler, tmp_path, monkeypatch):
    # an autofixed attempt whose autofix-N.rvl was never kept: the row's own
    # `ok` decides admission, and the attempt is still a refusal
    vdir = tmp_path / "old-run" / "33-game-loop" / "v2"
    vdir.mkdir(parents=True)
    src = CORPUS / "33-game-loop" / "v2" / "attempt-1.rvl"
    (vdir / "attempt-1.rvl").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    row = {"spec": "33-game-loop", "variant": "v2", "attempt": 1, "ok": True,
           "autofixed": [{"code": "G4"}]}
    (tmp_path / "old-run" / "results.jsonl").write_text(json.dumps(row) + "\n")
    monkeypatch.setattr(rescore, "RESULTS", tmp_path)
    [cell] = rescore.declaration_cells("old-run", *compiler)
    assert cell["by_autofix"] is True and cell["admitted_at"] == 1
    assert [r["code"] for r in cell["refusals"]] == ["G4"]
    # recorded as still red after the edit: not admitted
    row["ok"] = False
    (tmp_path / "old-run" / "results.jsonl").write_text(json.dumps(row) + "\n")
    [cell] = rescore.declaration_cells("old-run", *compiler)
    assert cell["admitted_at"] is None and cell["by_autofix"] is False

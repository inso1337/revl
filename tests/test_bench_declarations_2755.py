"""The program family of bench/specs.json (issue #2755).

Specs 31-34 are multi-component programs whose briefs pin the capabilities and
resources each may reach, so a missing undo or compensation, an undeclared
boundary or untrusted input in front of the shell is a decidable declaration
failure. They ride the existing spec shape (`id`, `brief`, `services`) plus an
optional `"family": "program"` key, and bench/run.py runs them unchanged.
No model, no network."""

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

from revl import RevlError, compile_source

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "bench"
RUN_PATH = BENCH / "run.py"
SPEC = importlib.util.spec_from_file_location("revl_bench_run_declarations", RUN_PATH)
bench_run = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench_run)

PROGRAM_IDS = ["31-web-handler", "32-pipeline", "33-game-loop", "34-build-system"]
SKELETON_HEADING = "Start from this skeleton"


def _specs():
    return json.loads((BENCH / "specs.json").read_text(encoding="utf-8"))["specs"]


def _program_specs():
    by_id = {s["id"]: s for s in _specs()}
    return [by_id[i] for i in PROGRAM_IDS if i in by_id]


def _skeleton(brief: str) -> str:
    head, _, rest = brief.partition(SKELETON_HEADING)
    assert rest, "the brief carries no skeleton"
    return rest.split("\n\n", 1)[1]


def test_program_specs_exist_and_are_well_formed():
    specs = _specs()
    ids = [s["id"] for s in specs]
    assert len(ids) == len(set(ids))
    assert [s["id"] for s in _program_specs()] == PROGRAM_IDS
    for spec in _program_specs():
        assert spec["family"] == "program"
        for key in ("id", "name", "services", "brief"):
            assert isinstance(spec[key], str) and spec[key].strip(), (spec["id"], key)
        assert "Reachable:" in spec["brief"], spec["id"]
    # the original thirty keep their shape: no family key appears on them
    assert all("family" not in s for s in specs if s["id"] not in PROGRAM_IDS)


@pytest.mark.parametrize("spec_id", PROGRAM_IDS)
def test_services_and_skeleton_compile(spec_id):
    spec = {s["id"]: s for s in _specs()}.get(spec_id)
    assert spec is not None, f"{spec_id} missing from bench/specs.json"
    name = spec_id.replace("-", "_")
    compile_source(spec["services"], name)
    # the skeleton compiles as a draft against the services the model is given
    compile_source(spec["services"] + "\n\n" + _skeleton(spec["brief"]), name)


def test_g9_is_in_play_for_the_build_system():
    spec = {s["id"]: s for s in _specs()}["34-build-system"]
    leaky = spec["services"] + (
        "\n\ncomponent Builder requires fs: Files, shell: Shell provides build: Build {\n"
        "  provide build {\n"
        "    fn build(target) {\n"
        "      let manifest = emit fs.read(target)\n"
        "      return emit shell.run(manifest)\n"
        "    }\n"
        "  }\n"
        "}\n")
    with pytest.raises(RevlError, match="G9"):
        compile_source(leaky, "build_leak")


def test_run_py_mock_runs_the_program_family_unchanged(tmp_path, monkeypatch):
    bench = tmp_path / "bench"
    bench.mkdir()
    shutil.copy(BENCH / "specs.json", bench / "specs.json")
    shutil.copytree(BENCH / "prompts", bench / "prompts")
    monkeypatch.setattr(bench_run, "BENCH", bench)
    monkeypatch.setattr(bench_run, "scoring_compiler", lambda: "test compiler")
    monkeypatch.setattr(bench_run.sys, "argv", [
        str(RUN_PATH), "--runner", "mock", "--variants", "v2,v2host",
        "--specs", ",".join(PROGRAM_IDS), "--label", "programs", "--max-iters", "2"])
    bench_run.main()
    rows = [json.loads(line) for line in
            (bench / "results" / "programs" / "results.jsonl")
            .read_text(encoding="utf-8").splitlines()]
    finals = {(r["spec"], r["variant"]): r for r in rows if r.get("summary")}
    assert sorted(finals) == sorted((i, v) for i in PROGRAM_IDS for v in ("v2", "v2host"))
    # the mock's second attempt is the spec's own services plus a clean probe,
    # so it is green only if each services block compiles under run.py's loader
    assert {r["green_at"] for r in finals.values()} == {2}

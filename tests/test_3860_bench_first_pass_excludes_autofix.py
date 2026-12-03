"""issue #3860: the summary's "first-pass compile" column must not count a cell
whose attempt 1 was refused and then admitted through the compiler's own
verified edit (`green_by_autofix`) — the model's first attempt did not compile.

Runs the mock runner against the real compiler with two specs: one whose
attempt 1 compiles clean, one whose attempt 1 is refused (T2) and goes green
only via `autofix-1.rvl`. The variant row must read first-pass 1/2 (not 2/2)
while the "green via autofix" column still reads 1/2.
"""

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_PATH = ROOT / "bench" / "run.py"
SPEC = importlib.util.spec_from_file_location("revl_bench_run_3860", RUN_PATH)
bench_run = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench_run)

# T2 is the only refusal the first compile reports; the verified edit patches
# it, so this cell is green at attempt 1 only through autofix.
T2_NULL = (
    "service Store { fn get() -> Str }\n\n"
    "fn first() -> Opt[Int] {\n  return null\n}\n"
)
# Compiles as written: a genuine first-pass compile.
CLEAN = (
    "service Store { fn get() -> Str }\n\n"
    "component Probe {\n  let m = effect Map.new() undo m.drop()\n}\n"
)
SERVICES = "service Store { fn get() -> Str }"


def _run(tmp_path, monkeypatch):
    bench = tmp_path / "bench"
    bench.mkdir()
    (bench / "specs.json").write_text(json.dumps({"specs": [
        {"id": "01-clean", "brief": "implement the service", "services": SERVICES},
        {"id": "02-fix", "brief": "implement the service", "services": SERVICES},
    ]}))
    monkeypatch.setattr(bench_run, "BENCH", bench)
    monkeypatch.setattr(bench_run, "load_variant_prompt", lambda variant: "system")
    monkeypatch.setattr(bench_run, "scoring_compiler", lambda: "test compiler")
    candidates = {"01-clean": [CLEAN], "02-fix": [T2_NULL, CLEAN]}

    def run_mock(system, prompt, spec, attempt):
        return {"text": f"```revl\n{candidates[spec['id']][attempt - 1]}```",
                "cost": 0.0, "model": "mock", "provider": "mock"}

    monkeypatch.setattr(bench_run, "run_mock", run_mock)
    monkeypatch.setattr(bench_run.sys, "argv", [
        str(RUN_PATH), "--runner", "mock", "--variants", "v2",
        "--specs", "01-clean,02-fix", "--label", "case", "--max-iters", "2"])
    bench_run.main()
    results = bench / "results" / "case"
    rows = [json.loads(line) for line in
            (results / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    finals = {r["spec"]: r for r in rows if r.get("summary")}
    summary = (results / "summary.md").read_text(encoding="utf-8")
    return finals, summary


def _variant_row(summary):
    header = next(line for line in summary.splitlines()
                  if line.startswith("| variant |"))
    row = next(line for line in summary.splitlines() if line.startswith("| v2 |"))
    columns = [c.strip() for c in header.strip("|").split("|")]
    values = [c.strip() for c in row.strip("|").split("|")]
    return dict(zip(columns, values))


def test_autofix_admitted_attempt_1_is_not_a_first_pass_compile(tmp_path, monkeypatch):
    finals, summary = _run(tmp_path, monkeypatch)

    # both cells are green at attempt 1, but only one compiled as written
    assert finals["01-clean"]["green_at"] == 1
    assert finals["01-clean"].get("green_by_autofix") in (False, None)
    assert finals["02-fix"]["green_at"] == 1
    assert finals["02-fix"]["green_by_autofix"] is True

    row = _variant_row(summary)
    # issue #3860: the autofix-admitted cell is subtracted from first-pass
    assert row["first-pass compile"].startswith("1/2"), row
    # ... while the "green via autofix" column still reports it
    assert row["green via autofix"] == "1/2", row
    assert row["green ≤ max iters"] == "2/2", row

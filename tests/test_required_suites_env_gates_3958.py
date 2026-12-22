"""The class-level rule against env-gated skips in REQUIRED suites (issue #3958,
roadmap item 446): `tools/check_required_suites_env_gates.py`, run in the
required `lint` job, refuses any skip in a required suite whose condition is
purely "an env var is absent" and whose job does not set that var.

Instance-level fixes exist (#1358, #2210, #2264, #2734, the per-file
`REVL_*_REQUIRED` switches); this pins the class rule: the gate is wired into
`lint`, its required-job list equals the branch-protection pin, it flags a
synthetic env-gated skip in a required job while leaving non-required suites
and toolchain-probe skips alone, and the real tree is green.

Pure-read guard: reads ci.yml, the pin file and the tool by path; imports no
revl.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import yaml
from _load_by_path import load_by_path

ROOT = Path(__file__).resolve().parents[1]
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
TOOL = ROOT / "tools" / "check_required_suites_env_gates.py"
PIN = ROOT / "tests" / "test_required_checks_pinned.py"


def _tool():
    assert TOOL.is_file(), (
        f"{TOOL} is missing: issue #3958's gate does not exist, so an "
        "env-gated skip in a required suite still reads as green")
    return load_by_path("check_required_suites_env_gates", TOOL)


def _workflow() -> dict:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))


def _enforced_today() -> frozenset[str]:
    """The ENFORCED_TODAY literal out of tests/test_required_checks_pinned.py."""
    tree = ast.parse(PIN.read_text(encoding="utf-8"))
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "ENFORCED_TODAY"):
            value = node.value
            if isinstance(value, ast.Call):  # frozenset({...})
                value = value.args[0]
            return frozenset(ast.literal_eval(value))
    raise AssertionError("ENFORCED_TODAY is gone from tests/test_required_checks_pinned.py")


def test_the_gate_runs_in_the_required_lint_job():
    lint = _workflow()["jobs"]["lint"]
    runs = [str(s.get("run", "")) for s in lint["steps"]]
    assert any("tools/check_required_suites_env_gates.py --self-test" in r for r in runs), \
        "the #3958 gate's self-test is not a lint step"
    assert any("tools/check_required_suites_env_gates.py --check" in r for r in runs), \
        "the #3958 gate is not a lint step: a required suite with an env-gated " \
        "skip would still read as green"
    jobs = _workflow()["jobs"]
    for name in _tool().REQUIRED_JOBS:
        assert name in jobs, f"required job {name!r} named by the gate is not a ci.yml job"


def test_required_jobs_match_the_branch_protection_pin():
    assert frozenset(_tool().REQUIRED_JOBS) == _enforced_today(), (
        "the gate's REQUIRED_JOBS drifted from the seven enforced contexts pinned "
        "in tests/test_required_checks_pinned.py; update both together")


def test_it_flags_an_env_gated_skip_in_a_required_suite_only(tmp_path):
    tool = _tool()
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    ci = tmp_path / ".github" / "workflows" / "ci.yml"
    ci.write_text(
        "name: ci\non: [push]\njobs:\n"
        "  backend-fake:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: pytest tests_fake/ -q\n"
        "  advisory:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: pytest tests_fake/ -q\n",
        encoding="utf-8")
    tdir = tmp_path / "tests_fake"
    tdir.mkdir()
    (tdir / "test_gated.py").write_text(
        "import os\nimport pytest\n\n\n"
        "@pytest.mark.skipif(not os.environ.get('REVL_FOO'), reason='needs REVL_FOO')\n"
        "def test_gated():\n    pass\n",
        encoding="utf-8")
    required = ("backend-fake",)
    problems = tool.violations(tmp_path, ci, required_jobs=required)
    assert [(v.job, v.file, v.var) for v in problems] == [
        ("backend-fake", "tests_fake/test_gated.py", "REVL_FOO")
    ], problems
    # the same file under a job NOT in the required list is never scanned
    assert not any(v.job == "advisory" for v in problems)
    # and the job setting the var is green
    ci.write_text(
        "name: ci\non: [push]\njobs:\n"
        "  backend-fake:\n    runs-on: ubuntu-latest\n    env:\n      REVL_FOO: '1'\n"
        "    steps:\n      - run: pytest tests_fake/ -q\n",
        encoding="utf-8")
    assert tool.violations(tmp_path, ci, required_jobs=required) == []


def test_the_real_tree_is_green_and_the_self_test_passes():
    tool = _tool()
    assert tool.violations(ROOT, CI_YML) == [], (
        "a required suite currently env-gate-skips on a var its job does not set: "
        + "; ".join(f"{v.job}:{v.file}:{v.line} ${v.var}" for v in tool.violations(ROOT, CI_YML)))
    done = subprocess.run(
        [sys.executable, str(TOOL), "--self-test"],
        capture_output=True, text=True, timeout=300, check=False, cwd=ROOT)
    assert done.returncode == 0, done.stdout + done.stderr

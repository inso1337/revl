#!/usr/bin/env python3
"""Lint/gate rule (issue #3958, roadmap item 446): a REQUIRED suite may not
env-gate-skip.

The failure shape this refuses, at the class level: a test in a suite a
required CI context runs reports SKIPPED because an environment variable is
absent, and a skip is green, so the suite reads as passing while it measured
nothing. Instance-level fixes exist (#1358, #2210, #2264, #2734 and the
per-file `REVL_*_REQUIRED` switches); this gate is the rule that catches the
NEXT instance instead of waiting for a defect to trip over it.

What it checks, statically, so it costs the `lint` job no runner time:

  1. The REQUIRED jobs (the seven contexts branch protection gates on, pinned
     in tests/test_required_checks_pinned.py -- REQUIRED_JOBS below must stay
     equal to that pin, and tests/test_required_suites_env_gates_3958.py
     asserts it) are read out of .github/workflows/ci.yml.
  2. Each required job's executing `run:` steps are parsed for pytest
     invocations and the paths they collect (the same `cd X && pytest Y`
     prefix rule tests/test_env_gated_skips_run_somewhere.py uses), and for
     the environment names the job sets: job-level `env:`, step-level `env:`,
     and inline `NAME=value pytest ...` prefixes. Steps that cannot fail the
     build (`if: false`, `continue-on-error: true`) prove nothing and are
     skipped, as are run-time selections (`pytest $SEL_PYTEST`).
  3. Every collected test file is AST-scanned for skips GATED ON an env var:
     a `pytest.mark.skipif(<cond>)` (decorator or `pytestmark`) or an
     `if <cond>: pytest.skip(...)` whose condition is PURELY an env read --
     `os.environ.get("N")`, `os.getenv("N")`, `os.environ["N"]`, or a
     module-level alias of one (`_X = os.environ.get("N")`, `skipif(not _X)`).
  4. A gate whose condition also probes a toolchain or a filesystem path
     (`skipif(JAVAC is None or not _C)`, or the cordis-wasm
     "runtime not found at ... (set CORDIS_WASM)" skip, whose condition is
     `path.exists()`) is NOT env-gated -- the env var there is an override or
     a require-flag, the class the #2264 conftest hook already owns. Those
     are deliberately not flagged here.
  5. Every env-gated skip site whose variable the required job does not set
     (and that is not ambient: PATH, HOME, GITHUB_*, ...) is a violation. The
     gate prints one loud line per violation naming the job, file, line,
     test and the env var, and exits 1: a required suite that skips on a
     missing env var can no longer read as green.

Non-required suites are never scanned, so optional suites (the heavy
frontend/conformance/formal jobs, advisory lanes) are unchanged.

WHAT IT DOES NOT KNOW: a variable set by the runner image rather than the
workflow (GITHUB_*, RUNNER_*) is treated as ambient. A skip gated on a var
set only in a NON-required job is still a violation for a required job --
that is the "right variable, wrong job" variant of item 430.

USAGE

    python3 tools/check_required_suites_env_gates.py           # gate (--check)
    python3 tools/check_required_suites_env_gates.py --check
    python3 tools/check_required_suites_env_gates.py --self-test
"""

from __future__ import annotations

import ast
import posixpath
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"

#: The seven required status contexts (tests/test_required_checks_pinned.py's
#: REQUIRED_CHECKS). `lint` runs no pytest itself; it is listed because it is
#: where THIS gate runs, and the guard test pins the two lists equal.
REQUIRED_JOBS = (
    "lint",
    "backend-python",
    "backend-typescript",
    "backend-wasm",
    "backend-rust",
    "backend-java",
    "backend-go",
)

#: Variables the OS, the runner image or GitHub itself owns: reading one is
#: not gating on a repo switch.
_AMBIENT = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LC_ALL",
    "LC_CTYPE", "TMPDIR", "PWD", "OLDPWD", "SHLVL", "HOSTNAME", "TZ", "EDITOR",
    "PAGER", "PYTHONPATH", "PYTHON", "SHELL",
})
_AMBIENT_PREFIXES = ("GITHUB_", "RUNNER_", "CI", "BUILD_")

_SHELL_SEPARATOR = {"|", "||", "&&", "&", ";", ">", ">>", "<"}
_RUN_TIME_SELECTION = re.compile(r"^\$\{?[A-Za-z_][A-Za-z0-9_]*\}?$")


@dataclass(frozen=True)
class Violation:
    job: str
    file: str          # repo-relative
    line: int
    var: str
    context: str       # "skipif" or "if-skip"


def _is_ambient(name: str) -> bool:
    return name in _AMBIENT or name.startswith(_AMBIENT_PREFIXES)


def _shell_tokens(line: str) -> list[str]:
    out, cur, quote = [], "", ""
    for ch in line:
        if quote:
            if ch == quote:
                quote = ""
            else:
                cur += ch
        elif ch in "\"'":
            quote = ch
        elif ch.isspace():
            if cur:
                out.append(cur)
                cur = ""
        else:
            cur += ch
    if cur:
        out.append(cur)
    return out


def _pytest_targets(run: str) -> list[str]:
    """Repo-relative paths a `run:` block hands to pytest (same rule as
    tests/test_env_gated_skips_run_somewhere.py::_pytest_targets)."""
    targets: list[str] = []
    for line in run.splitlines():
        if "pytest" not in line or line.lstrip().startswith("#"):
            continue
        prefix = ""
        cd_match = re.search(r"cd\s+([\w./-]+)\s*&&", line)
        if cd_match:
            prefix = cd_match.group(1).rstrip("/") + "/"
        tokens = _shell_tokens(line)
        at = next((i for i, token in enumerate(tokens)
                   if posixpath.basename(token) == "pytest"), None)
        if at is None:
            continue
        args = tokens[at + 1:]
        end = next((i for i, arg in enumerate(args) if arg in _SHELL_SEPARATOR),
                   len(args))
        args = args[:end]
        if any(_RUN_TIME_SELECTION.fullmatch(a) for a in args):
            continue
        paths = [a for a in args
                 if not a.startswith("-") and (a.endswith(".py") or "/" in a)]
        if not paths:
            targets.append(prefix or ".")
        targets += [_normalized(prefix + p) for p in paths]
    return targets


def _normalized(target: str) -> str:
    tail = "/" if target.endswith("/") else ""
    return posixpath.normpath(target) + tail


_LEADING_ENV = re.compile(r"(?:^|[|&;]\s*)((?:[A-Za-z_][A-Za-z0-9_]*=\S*\s*)+)")
_ENV_NAME = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=")


def _inline_env_names(run: str) -> set[str]:
    """`NAME=value pytest ...` prefixes: shell env assignments before a command."""
    names: set[str] = set()
    for line in run.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for seg in re.split(r"\|\||&&|[|&;]", line):
            m = _LEADING_ENV.match(seg.strip())
            if m:
                names.update(_ENV_NAME.findall(m.group(1)))
    return names


def _never_gates(spec: dict) -> bool:
    if spec.get("continue-on-error") is True:
        return True
    cond = spec.get("if")
    return cond is False or str(cond).replace(" ", "") in ("false", "${{false}}")


def _job_pytest_files(job_spec: dict, root: Path) -> dict[str, set[str]]:
    """repo-relative collected file -> env names the job sets for it. Only
    steps that can actually fail the build."""
    job_env = {str(k) for k in (job_spec.get("env") or {})}
    files: dict[str, set[str]] = {}
    for step in job_spec.get("steps") or []:
        step = step or {}
        if _never_gates(step) or "run" not in step:
            continue
        run = str(step["run"])
        env = job_env | {str(k) for k in (step.get("env") or {})} | _inline_env_names(run)
        for target in _pytest_targets(run):
            for rel in _expand_target(target, root):
                files.setdefault(rel, set()).update(env)
    return files


def _expand_target(target: str, root: Path) -> list[str]:
    """The repo-relative test files a pytest target collects."""
    if target in (".", ""):
        base = root
    else:
        p = root / target.rstrip("/")
        if not p.exists():
            return []
        if p.is_file():
            return [target.rstrip("/")]
        base = p
    out = []
    for f in sorted(base.rglob("test_*.py")):
        rel = f.relative_to(root).as_posix()
        if ".venv" in rel or "node_modules" in rel:
            continue
        out.append(rel)
    return out


# --------------------------------------------------------------------------- #
# AST scan: env-gated skip sites in one test file
# --------------------------------------------------------------------------- #

def _env_read_name(node: ast.AST) -> str | None:
    """The literal variable name an `os.environ.get("N")` / `os.getenv("N")` /
    `os.environ["N"]` expression reads, else None."""
    if isinstance(node, ast.Call):
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr in ("get", "getenv")
                and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            base = func.value
            if (isinstance(base, ast.Attribute) and base.attr == "environ"
                    and isinstance(base.value, ast.Name) and base.value.id == "os"):
                return node.args[0].value
            if (isinstance(base, ast.Name) and base.id == "os"
                    and func.attr == "getenv"):
                return node.args[0].value
    if isinstance(node, ast.Subscript):
        if (isinstance(node.value, ast.Attribute) and node.value.attr == "environ"
                and isinstance(node.value.value, ast.Name)
                and node.value.value.id == "os"
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)):
            return node.slice.value
    return None


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Module-level `_X = os.environ.get("N")` (and friends): name -> var."""
    out: dict[str, str] = {}
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if (isinstance(target, ast.Name) and value is not None
                and (name := _env_read_name(value)) is not None):
            out[target.id] = name
    return out


def _condition_vars(cond: ast.AST, aliases: dict[str, str]) -> tuple[set[str], bool]:
    """(env vars the condition reads, is the condition PURELY about them).

    Pure means: no toolchain/filesystem probe beside the env read, so the env
    var alone decides the skip. `skipif(JAVAC is None or not _C)` is not pure
    (javac may be the reason); `skipif(not _C)` is.
    """
    vars_: set[str] = set()
    state = {"pure": True}

    def visit(node: ast.AST) -> None:
        name = _env_read_name(node)
        if name is not None:
            vars_.add(name)
            return  # do not descend into the read's own attribute chain
        if isinstance(node, ast.Name):
            if node.id in aliases:
                vars_.add(aliases[node.id])
            elif node.id not in ("os", "True", "False", "None"):
                state["pure"] = False
            return
        if isinstance(node, ast.Call):
            state["pure"] = False  # a probe or constructor beside the env read
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(cond)
    return vars_, state["pure"]


def _is_skip_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "skip"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "pytest")


def _is_skipif_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "skipif")


def env_gated_skips(path: Path) -> list[tuple[int, str, str]]:
    """(line, env var, "skipif"|"if-skip") for every PURELY env-gated skip site
    in one test file."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    aliases = _aliases(tree)
    sites: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_skipif_call(node) and node.args:
            vars_, pure = _condition_vars(node.args[0], aliases)
            if pure:
                for v in sorted(vars_):
                    sites.append((node.lineno, v, "skipif"))
        elif isinstance(node, ast.If):
            body_skips = [n for n in ast.walk(node) if _is_skip_call(n)]
            if not body_skips:
                continue
            vars_, pure = _condition_vars(node.test, aliases)
            if pure:
                for v in sorted(vars_):
                    sites.append((node.lineno, v, "if-skip"))
    return sites


# --------------------------------------------------------------------------- #
# The gate
# --------------------------------------------------------------------------- #

def violations(root: Path, ci_yml: Path, required_jobs=REQUIRED_JOBS) -> list[Violation]:
    doc = yaml.safe_load(ci_yml.read_text(encoding="utf-8")) or {}
    jobs = doc.get("jobs") or {}
    out: list[Violation] = []
    site_cache: dict[str, list[tuple[int, str, str]]] = {}
    for job in required_jobs:
        spec = jobs.get(job)
        if not spec or _never_gates(spec):
            continue
        for rel, env in sorted(_job_pytest_files(spec, root).items()):
            if rel not in site_cache:
                path = root / rel
                site_cache[rel] = (env_gated_skips(path)
                                   if path.is_file() else [])
            for line, var, context in site_cache[rel]:
                if var in env or _is_ambient(var):
                    continue
                out.append(Violation(job, rel, line, var, context))
    return sorted(out, key=lambda v: (v.job, v.file, v.line, v.var))


def _check(root: Path = ROOT, ci_yml: Path = CI_YML) -> int:
    problems = violations(root, ci_yml)
    for v in problems:
        print(
            f"ENV-GATED SKIP IN A REQUIRED SUITE: job {v.job!r} runs {v.file}:{v.line} "
            f"({v.context}) which skips on ${v.var}, and that job does not set {v.var}. "
            f"A skip is green, so this suite reads as passing while it measures nothing. "
            f"Set {v.var} in job {v.job!r} (or move the test out of the required suite). "
            f"(issue #3958)"
        )
    if problems:
        print(f"{len(problems)} env-gated skip(s) in required suites; refusing. (issue #3958)")
        return 1
    print("no env-gated skips in any required suite (issue #3958): OK")
    return 0


# --------------------------------------------------------------------------- #
# Self-test: synthetic workflows and test files, so the gate proves it can red
# --------------------------------------------------------------------------- #

_FAKE_TEST_ENV_GATED = '''\
import os
import pytest


@pytest.mark.skipif(not os.environ.get("REVL_FOO"), reason="needs REVL_FOO")
def test_env_gated():
    pass
'''

_FAKE_TEST_ENV_SET = '''\
import os
import pytest

_C = os.environ.get("REVL_BAR")


@pytest.mark.skipif(not _C, reason="needs REVL_BAR")
def test_alias_gated():
    pass
'''

_FAKE_TEST_FS_PROBE = '''\
import os
from pathlib import Path
import pytest


def test_fs_probe():
    root = os.environ.get("REVL_ROOT") or str(Path.home() / "sub")
    if not (Path(root) / "runtime.py").exists():
        pytest.skip(f"runtime not found at {root} (set REVL_ROOT)")
'''

_FAKE_TEST_MIXED = '''\
import shutil
import os
import pytest

_C = os.environ.get("REVL_CORDIS")


@pytest.mark.skipif(shutil.which("javac") is None or not _C, reason="needs javac and REVL_CORDIS")
def test_mixed():
    pass
'''

_FAKE_WORKFLOW = '''\
name: ci
on: [push, pull_request]
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: python3 tools/check_required_suites_env_gates.py --check
  backend-fake:
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests_fake/ -q
  backend-fake-sets:
    runs-on: ubuntu-latest
    env:
      REVL_FOO: "1"
    steps:
      - run: pytest tests_fake/ -q
  advisory:
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests_fake/ -q
'''


def _self_test() -> int:
    failures: list[str] = []

    def expect(cond: bool, msg: str) -> None:
        if not cond:
            failures.append(msg)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".github" / "workflows").mkdir(parents=True)
        ci = root / ".github" / "workflows" / "ci.yml"
        ci.write_text(_FAKE_WORKFLOW, encoding="utf-8")
        tdir = root / "tests_fake"
        tdir.mkdir()
        (tdir / "test_env_gated.py").write_text(_FAKE_TEST_ENV_GATED, encoding="utf-8")
        (tdir / "test_alias.py").write_text(_FAKE_TEST_ENV_SET, encoding="utf-8")
        (tdir / "test_fs.py").write_text(_FAKE_TEST_FS_PROBE, encoding="utf-8")
        (tdir / "test_mixed.py").write_text(_FAKE_TEST_MIXED, encoding="utf-8")

        # `advisory` is deliberately NOT in the required list: its env-gated
        # skip must not be flagged.
        required = ("lint", "backend-fake", "backend-fake-sets")
        problems = violations(root, ci, required_jobs=required)
        by = {(v.job, v.file, v.var) for v in problems}
        expect(("backend-fake", "tests_fake/test_env_gated.py", "REVL_FOO") in by,
               f"env-gated skipif on unset var not flagged: {by}")
        expect(("backend-fake", "tests_fake/test_alias.py", "REVL_BAR") in by,
               f"aliased skipif on unset var not flagged: {by}")
        expect(("backend-fake-sets", "tests_fake/test_env_gated.py", "REVL_FOO") not in by,
               f"var set in job env still flagged: {by}")
        expect(not any(v.job == "advisory" for v in problems),
               f"non-required job scanned: {problems}")
        expect(not any(v.var == "REVL_ROOT" for v in problems),
               f"filesystem-probe skip that merely mentions an env var was flagged: {problems}")
        expect(not any(v.var == "REVL_CORDIS" for v in problems),
               f"mixed toolchain+env condition was flagged: {problems}")

        # inline `NAME=value pytest ...` counts as set
        wf2 = _FAKE_WORKFLOW.replace(
            "      - run: pytest tests_fake/ -q\n  backend-fake-sets:",
            "      - run: REVL_FOO=1 REVL_BAR=1 pytest tests_fake/ -q\n  backend-fake-sets:")
        ci.write_text(wf2, encoding="utf-8")
        problems = violations(root, ci, required_jobs=required)
        expect(not any(v.job == "backend-fake" for v in problems),
               f"inline env prefix not credited: {[(v.job, v.file, v.var) for v in problems]}")

        # `if: false` / continue-on-error steps prove nothing
        wf3 = _FAKE_WORKFLOW.replace(
            "      - run: pytest tests_fake/ -q\n  backend-fake-sets:",
            "      - run: pytest tests_fake/ -q\n        if: false\n  backend-fake-sets:")
        ci.write_text(wf3, encoding="utf-8")
        problems = violations(root, ci, required_jobs=required)
        expect(not any(v.job == "backend-fake" for v in problems),
               f"if:false step still scanned: {problems}")

    # the real tree must be green
    real = violations(ROOT, CI_YML)
    expect(real == [], f"real tree has violations: {real}")

    if failures:
        for f in failures:
            print(f"SELF-TEST FAIL: {f}")
        return 1
    print("self-test: OK (flags env-gated skips in required jobs only; real tree green)")
    return 0


def main(argv: list[str]) -> int:
    if "--self-test" in argv:
        return _self_test()
    return _check()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

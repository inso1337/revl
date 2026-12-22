"""Every demo program must RUN in CI on its target tier, not merely typecheck.

Issue #3959 (roadmap item 453): a demo that is only typechecked is prose. The
ts acceptance demo sat wrong for months because `tsc --noEmit` covered the
file while nothing executed it; the same held for most of `demo/`, several of
which fail at runtime on main today (measured, see ALLOWED below — those are
filed findings, not reasons to leave the rest unwired).

So this test enumerates the demo ENTRYPOINTS — every `*.py` / `*.mts` under
`demo/` minus the named helper modules that are imported, not run — and
requires each one to be executed by either

  * an unconditional `run:` step in `.github/workflows/ci.yml` that names the
    demo's repo-relative path (a step with an `if:` is a step that can go
    quiet, the shape tests/test_env_gated_skips_run_somewhere.py polices), or
  * a `tests/` wrapper that subprocess-runs it (the flagship, escape and E3
    demos ride this way, and the affected-suite selector maps a change to the
    named demo onto exactly that wrapper).

A demo in neither place fails the build here, in the `frontend` job, with no
toolchain needed — a runtime probe cannot police this, because the probe would
live inside the very job that might stop running the step. The tier jobs run
on pull requests whenever the diff touches `demo/` (`ci_backends` does not
treat `demo/` as blind), so wiring a demo into its target tier's job covers
both the full CI path and the affected-suite path.

ALLOWED is the explicit exemption table: demos that cannot run green in CI on
main today, each with the measured reason. It is fail-safe in both directions:
an entry that no longer exists fails (the table cannot go stale silently), and
a demo removed from ALLOWED without being wired fails like any other unwired
demo. The exit-code contract is the demo's own: every demo program exits
non-zero on a failed check, and CI's default `bash -e` turns that into a red
job.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
DEMO_DIR = ROOT / "demo"

#: Modules under demo/ that are imported by a demo, not run as a program.
#: Every entry must exist, so the list cannot drift from the tree silently.
HELPERS = frozenset({
    "demo/hostruntime.py",            # imported by demo/live.py
    "demo/evolve_bridge.py",          # imported by demo/self_evolve.py
    "demo/escape/programs.py",        # imported by demo/escape/run_demo.py
    "demo/legacy_enterprise/programs.py",  # imported by demo/legacy_enterprise/run_demo.py
})

#: Demos that fail at runtime (or cannot be provisioned) on main as of this
#: change, measured by running them: repo-relative path -> why exempt. These
#: are findings of issue #3959, recorded here so the exemption is a decision,
#: not an oversight. Removing an entry without wiring the demo fails below.
ALLOWED = {
    "demo/self_evolve.py": (
        "fails at runtime on main: Session.swap() is missing the required "
        "keyword-only argument 'agent_authored' (TypeError, exit 1)"
    ),
    "demo/bridge_pypy.py": (
        "fails at runtime on main: check 'lifo-inverses' reports the "
        "consumer's inverses replayed as [] (exit 1)"
    ),
    "demo/bridge_pyjava.py": (
        "demo's javac line omits backends/java/placement/Estop.java, so the "
        "stub compile fails with 11 'cannot find symbol: Estop' errors"
    ),
    "demo/bridge_java_adt.py": (
        "same javac gap as bridge_pyjava.py: Estop.java missing from the "
        "stub compile (exit 1 before any check runs)"
    ),
    "demo/bridge_pyjava_real.py": (
        "needs a network clone of cordis4j plus the real reactive runtime "
        "(REVL_CORDIS4J_CLASSES); not provisionable in a tier job"
    ),
}


def _entrypoints() -> list[str]:
    """Every runnable demo program, as repo-relative posix paths."""
    out = []
    for p in sorted(DEMO_DIR.rglob("*")):
        if p.suffix in (".py", ".mts") and p.is_file():
            rel = p.relative_to(ROOT).as_posix()
            if rel not in HELPERS:
                out.append(rel)
    return out


def _ci_run_steps(text: str) -> list[tuple[str, bool]]:
    """Every `run:` command in ci.yml with whether an `if:` gate is attached.

    ci.yml is read as TEXT on purpose: PyYAML is not a declared dependency of
    this project, so a yaml-parsing guard would `importorskip` in exactly the
    environments it is supposed to police (same reason as
    tests/test_ts_demo_runs_in_ci.py).
    """
    steps: list[tuple[str, bool]] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^\s*- run:\s*(.+?)\s*$", line)
        if not m:
            continue
        gated = "if:" in m.group(1)
        # a bare `- run:` one-liner; an `if:` on the following lines attaches
        # to the same step
        for nxt in lines[i + 1: i + 3]:
            if re.match(r"^\s+- ", nxt):
                break
            if re.match(r"\s+if:", nxt):
                gated = True
        steps.append((m.group(1), gated))
    return steps


def _path_chain_segments(node: ast.AST) -> list[str]:
    """The trailing run of string constants in a `x / "a" / "b"` chain, the
    way these files spell a repo path (`ROOT / "demo" / "escape" / "run_demo.py"`
    yields ["demo", "escape", "run_demo.py"])."""
    out: list[str] = []
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        right = node.right
        if not (isinstance(right, ast.Constant) and isinstance(right.value, str)):
            return list(reversed(out))
        out.append(right.value)
        node = node.left
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        out.append(node.value)
    return list(reversed(out))


def _subprocess_run_names(tree: ast.AST) -> set[str]:
    """Names passed as arguments to subprocess.run/check_call/Popen calls."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr not in ("run", "check_call", "check_output", "Popen"):
            continue
        owner = node.func.value
        if not (isinstance(owner, ast.Name) and owner.id == "subprocess"):
            continue
        for arg in (*node.args, *(k.value for k in node.keywords)):
            for sub in ast.walk(arg):
                if isinstance(sub, ast.Name):
                    names.add(sub.id)
    return names


def _test_wrappers() -> dict[str, str]:
    """demo path -> the tests/ file that subprocess-runs it, if any.

    A prose mention of the path is not coverage (tests/test_336_no_bare_python_
    m_revl.py lists demo/bridge_pyadt.py in a table and calls subprocess for
    an unrelated venv build): the path must be built into a variable that is
    actually passed to a subprocess call.
    """
    wrappers: dict[str, str] = {}
    for t in sorted((ROOT / "tests").glob("test_*.py")):
        try:
            tree = ast.parse(t.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        run_names = _subprocess_run_names(tree)
        if not run_names:
            continue
        built: dict[str, str] = {}  # variable name -> repo-relative path
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.BinOp):
                segs = _path_chain_segments(node.value)
                if len(segs) > 1 and segs[0] == "demo":
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            built[target.id] = "/".join(segs)
        for name, path in built.items():
            if name in run_names and path not in wrappers:
                wrappers[path] = t.name
    return wrappers


def _coverage(ci_text: str) -> dict[str, str]:
    """demo path -> what executes it ('ci:<cmd>' or 'test:<file>'), or '' if
    nothing does."""
    steps = _ci_run_steps(ci_text)
    wrappers = _test_wrappers()
    cov: dict[str, str] = {}
    for demo in _entrypoints():
        if demo in wrappers:
            cov[demo] = f"test:{wrappers[demo]}"
            continue
        hit = next((cmd for cmd, gated in steps if demo in cmd), "")
        cov[demo] = f"ci:{hit}" if hit else ""
    return cov


def test_every_demo_program_is_executed_somewhere() -> None:
    ci_text = CI.read_text(encoding="utf-8")
    cov = _coverage(ci_text)
    unwired = [d for d in cov if not cov[d] and d not in ALLOWED]
    assert not unwired, (
        "demo programs with no CI execution and no test wrapper: "
        + ", ".join(sorted(unwired))
        + ". A demo that is only typechecked is prose (issue #3959): wire it "
        "into its target tier's job in .github/workflows/ci.yml as an "
        "unconditional `run:` step, or subprocess-run it from a tests/ "
        "wrapper, or add a measured reason to ALLOWED in this file."
    )


def test_ci_steps_that_run_demos_are_unconditional() -> None:
    steps = _ci_run_steps(CI.read_text(encoding="utf-8"))
    for demo, cov in _coverage(CI.read_text(encoding="utf-8")).items():
        if not cov.startswith("ci:"):
            continue
        cmd = cov[3:]
        gated = next(g for c, g in steps if c == cmd)
        assert not gated, (
            f"the CI step running {demo} gained an `if:` gate: {cmd!r}. A "
            "step that can skip is a step that can go quiet — that is how "
            "the ts demo rotted unnoticed (issue #3959)."
        )


def test_exemption_table_matches_the_tree() -> None:
    for path in (*HELPERS, *ALLOWED):
        assert (ROOT / path).exists(), (
            f"{path} is listed in this test but does not exist; the table "
            "has drifted from the tree — update it, do not delete the entry "
            "silently"
        )


def test_gate_is_non_vacuous() -> None:
    """Deleting one wired step from ci.yml must make the gate fail: a guard
    nobody has watched fire is not known to work."""
    ci_text = CI.read_text(encoding="utf-8")
    assert _coverage(ci_text), "gate reads no demos at all"
    wired = [d for d, c in _coverage(ci_text).items() if c.startswith("ci:")]
    assert wired, "no demo is wired into ci.yml; nothing to delete"
    victim = sorted(wired)[0]
    cmd = _coverage(ci_text)[victim][3:]
    stripped = re.sub(rf"^\s*- run:.*{re.escape(cmd)}.*\n", "", ci_text, flags=re.M)
    stripped = re.sub(r"^\s*env:\n(?:\s+NO_COLOR:.*\n)+", "", stripped, flags=re.M)
    cov = _coverage(stripped)
    assert victim not in ALLOWED and not cov[victim], (
        f"removing the step running {victim} did not make the gate fail"
    )

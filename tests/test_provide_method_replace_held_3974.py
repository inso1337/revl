"""Issue #3974: a provide method replaces a held resource, on py and ts.

The lifecycle tests live in tests/rvl/provide_method_replace_held_3974.rvl:
a component holding handles in an activation-scope owner pool replaces the
current one from a provide method — early release of the old handle
(`effect o.dispose() undo o.dispose()`), request-scoped acquisition of the
replacement (`let h = effect spawn … undo h.dispose()`), and parking the new
handle in the pool — and an `abort` between the release and the acquire
leaves no residue. The frontend change that admits the pool store is the F9
owner-pool slot in src/revl/lower.py (`_f9_reads_not_retains`), pinned by
tests/test_ownership_modes_308.py.

This file runs the same module on both tiers: py is the reference (the
harness's `check` also runs it), ts needs vitest installed in
backends/typescript (`cd backends/typescript && npm ci`), and a missing
toolchain is a skip, never a pass.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "tests" / "rvl" / "provide_method_replace_held_3974.rvl"


def _revl_test(*args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-P", "-m", "revl", "test", *args],
                          cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=900)


def _run_or_skip(backend: str, *args: str) -> subprocess.CompletedProcess:
    """Run `revl test` and turn a tier skip into a pytest skip.

    `revl test` exits 1 for any non-pass outcome, printing
    `[backend] skip: reason` to stderr. A missing toolchain (no cordis-py on
    the py tier, no vitest on ts) is an environment report, not a failure of
    this change, so it skips here rather than reding the suite.
    """
    result = _revl_test(*args)
    if result.returncode != 0:
        marker = f"[{backend}] skip:"
        for line in (result.stdout + result.stderr).splitlines():
            if marker in line:
                pytest.skip(f"{backend}: {line.split(marker, 1)[1].strip()}")
    return result


def test_py_replace_held_resource_from_a_provide_method():
    result = _run_or_skip("py", str(MODULE))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[py] pass: 2 test(s) passed" in result.stdout


def test_ts_replace_held_resource_from_a_provide_method():
    if shutil.which("node") is None or not (
            ROOT / "backends" / "typescript" / "node_modules" / ".bin" / "vitest"
    ).exists():
        pytest.skip("vitest is not installed in backends/typescript, or no node")
    result = _run_or_skip("ts", "--backend", "ts", str(MODULE))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[ts] pass:" in result.stdout
    assert "2 test(s) passed" in result.stdout

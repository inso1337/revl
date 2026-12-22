"""Run `revl test` over every tracked .rvl under stdlib/ and tools/ with `test` blocks.

Temporary bridge: CI runs `pytest tests/` but not `revl test`, so without this
file the `test` blocks ported out of pytest would silently stop running. Delete
it once .github/workflows/ci.yml runs `revl test` on these files directly.
Plumbing only: no behaviour is asserted here, the blocks themselves assert it.
"""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl.test import required_tiers  # noqa: E402

_TEST_BLOCK = re.compile(r'^\s*test\s+"', re.MULTILINE)


def _files():
    out = subprocess.run(["git", "ls-files", "stdlib/*.rvl", "tools/*.rvl"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout.split()
    return [f for f in out if _TEST_BLOCK.search((ROOT / f).read_text(encoding="utf-8"))]


def _revl(*args):
    return subprocess.run([sys.executable, "-m", "revl", "test", *args],
                          cwd=ROOT, capture_output=True, text=True)


@pytest.mark.parametrize("backend", ["py", "rust"])
@pytest.mark.parametrize("path", _files())
def test_revl_test_blocks_pass(path, backend):
    if backend == "rust" and shutil.which("cargo") is None and "rust" not in required_tiers():
        pytest.skip("cargo not on PATH and rust not in REVL_REQUIRE_TIERS")
    listed = re.search(r"^(\d+) test\(s\) collected$", _revl("--list", path).stdout, re.MULTILINE)
    run = _revl("--backend", backend, path)
    passed = re.search(rf"^\[{backend}\] pass: (?:cargo test: )?(\d+) test\(s\) passed",
                       run.stdout, re.MULTILINE)
    assert run.returncode == 0 and listed and passed, run.stdout + run.stderr
    assert 0 < int(passed.group(1)) == int(listed.group(1)), run.stdout

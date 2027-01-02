"""Issue #4393 (PERF-44): `src/revl/__main__.py` imported
`from .compiler import compile_files` at top level, putting the whole
compiler chain (~43 modules) on the load path of every `revl <cmd>` spawn —
including commands that never compile. The #2196 fix deferred the handler
modules but left this import.

The fix: the import moved into the functions that use it, and a
module-level `__getattr__` re-exports `compile_files` on first attribute
access (PEP 562, the pattern `revl/__init__.py` documents), so
`from revl.__main__ import compile_files` keeps working. Measured on
`import revl.__main__` under `-X importtime`: 144 modules / 110 ms cumulative
before, 105 modules / 44 ms after.

These tests spawn a real `revl --help` (which never compiles) under
`-X importtime` and assert the compiler chain stays off the load path,
that a real compile still imports it, and that the re-export resolves.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "counter_pair.rvl"


def _imported_by(argv: list[str], cwd: Path) -> tuple[subprocess.CompletedProcess, set[str]]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if part)
    env.pop("COVERAGE_PROCESS_START", None)
    proc = subprocess.run(
        [sys.executable, "-X", "importtime", "-P", "-m", "revl", *argv],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=300,
        check=False)
    modules = {line.rsplit("|", 1)[-1].strip()
               for line in proc.stderr.splitlines()
               if line.startswith("import time:")}
    return proc, modules


def test_help_spawn_does_not_import_the_compiler(tmp_path):
    """`revl --help` never compiles: the compiler chain stays off the load
    path (base imported revl.compiler, revl.parser, revl.lower, ...)."""
    proc, modules = _imported_by(["--help"], tmp_path)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "usage: revl" in proc.stdout
    loaded = sorted(name for name in ("revl.compiler", "revl.parser", "revl.lower",
                                     "revl.typecheck", "revl.emit")
                    if name in modules)
    assert loaded == [], f"`revl --help` imported {loaded}"


def test_compile_spawn_still_imports_the_compiler(tmp_path):
    """The probe works: a real compile imports the compiler and emits IR."""
    out = tmp_path / "ir.json"
    proc, modules = _imported_by(["compile", str(EXAMPLE), "-o", str(out)],
                                 tmp_path)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "revl.compiler" in modules and "revl.parser" in modules
    assert json.loads(out.read_text(encoding="utf-8"))["components"]


def test_compile_files_reexport_still_resolves():
    """`from revl.__main__ import compile_files` answers with the compiler's
    own object, lazily (PEP 562 `__getattr__`)."""
    import revl.compiler
    from revl.__main__ import compile_files

    assert compile_files is revl.compiler.compile_files

    import revl.__main__ as main_module
    assert main_module.compile_files is revl.compiler.compile_files
    with pytest.raises(AttributeError):
        main_module.no_such_name_4393

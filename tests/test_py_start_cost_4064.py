"""Running an emitted py module loads neither the compiler nor asyncio (#4064).

A process that only calls a function of a kept emitted module paid for the
parser, the checker and the lowering (`import revl` imported them) and for
asyncio (the runtime imported it at module level). Both now load on first use.

Every probe runs in a fresh interpreter and reads `sys.modules`, never a clock:
which modules a start loads is what decides its cost, and it is deterministic.
The rest pins what loading late must not change: each public name resolves in
any order, from any spelling and from racing threads, to the one object its
home module defines.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import revl
from _load_by_path import load_by_path
from revl import compile_source
from revl._paths import python_backend_emitter

ROOT = Path(__file__).resolve().parents[1]

#: Uses `Ok`, `Err` and nothing else of the runtime.
SOURCE = """
fn check(cmd: Str) -> Result[Str, Str] {
  if (cmd == "") { return Err("empty") }
  return Ok(cmd)
}
fn verdict(cmd: Str) -> Str {
  return match check(cmd) { Ok(c) => c, Err(e) => e }
}
"""

PUBLIC = {
    "compile_files": "revl.compiler", "compile_source": "revl.compiler",
    "migrate_source": "revl.fmt", "RevlError": "revl.errors",
    "AdmissionProfile": "revl.admit_profile", "manifest_wire": "revl.manifest",
}

COMPILER = {"revl.compiler", "revl.parser", "revl.lexer", "revl.lower",
            "revl.typecheck", "revl.taint"}


def _run(code: str, *path: Path):
    """The JSON the last line of `code` prints, run in a fresh interpreter.
    `before` holds the modules the interpreter itself (and its site) loaded."""
    prologue = (f"import json, sys; sys.path[:0] = {[str(p) for p in path]!r}\n"
                "before = set(sys.modules)\n")
    done = subprocess.run([sys.executable, "-c", prologue + textwrap.dedent(code)],
                          capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def emitted(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("emitted_4064")
    text = python_backend_emitter().emit(compile_source(SOURCE, "gate.rvl"))
    assert "from runtime import Err, Ok\n" in text
    (out / "gate_4064.py").write_text(text, encoding="utf-8")
    return out


def test_an_ok_err_module_starts_without_the_compiler_or_asyncio(emitted):
    loaded = set(_run("""
        from revl._paths import python_backend_first
        python_backend_first()
        import gate_4064
        assert gate_4064.verdict("ls") == "ls"
        assert gate_4064.verdict("") == "empty"
        print(json.dumps(sorted(set(sys.modules) - before)))
        """, ROOT / "src", emitted))
    assert {"runtime", "gate_4064", "revl"} <= loaded  # the probe ran the module
    assert sorted(loaded & COMPILER) == []
    assert sorted(m for m in loaded if m.split(".")[0] == "asyncio") == []


def test_the_runtime_alone_does_not_load_asyncio():
    loaded = set(_run("""
        import runtime
        for name in runtime.__all__:
            getattr(runtime, name)
        print(json.dumps(sorted(set(sys.modules) - before)))
        """, ROOT / "backends" / "python"))
    assert "runtime" in loaded
    assert "asyncio" not in loaded


def test_the_runtime_still_runs_its_async_paths_from_a_cold_start():
    """The functions that used the module-level `asyncio` name, each run in a
    process where nothing has imported it for them beforehand."""
    got = _run("""
        import runtime
        assert "asyncio" not in set(sys.modules) - before
        branch = runtime._revl_branch(lambda: 7)
        try:
            branch.send(None)
        except StopIteration as stop:
            ok = [stop.value.ok, stop.value.value]
        import asyncio
        async def cancelled():
            raise asyncio.CancelledError()
        async def main():
            values = await runtime._revl_parallel([lambda: 1, cancelled])
            stop = asyncio.Event()
            pump = asyncio.ensure_future(runtime.pump_clock_from_wall(stop, 0.001))
            await asyncio.sleep(0.01)
            stop.set()
            await pump
            return [values[0].value, type(values[1].error).__name__]
        print(json.dumps(ok + asyncio.run(main())))
        """, ROOT / "backends" / "python")
    assert got == [True, 7, 1, "CancelledError"]


def test_importing_the_package_does_not_import_the_compiler():
    loaded = set(_run("""
        import revl, revl._paths
        print(json.dumps(sorted(set(sys.modules) - before)))
        """, ROOT / "src"))
    assert "revl" in loaded
    assert sorted(loaded & COMPILER) == []


@pytest.mark.parametrize("name", sorted(PUBLIC))
def test_each_public_name_is_its_home_modules_object_when_asked_first(name):
    """Asked for first in a fresh process, so no other name loaded it."""
    got = _run(f"""
        from revl import {name} as first
        import importlib, pickle, revl
        home = importlib.import_module({PUBLIC[name]!r})
        star = {{}}
        exec("from revl import *", star)
        print(json.dumps([
            first is home.{name}, first is revl.{name},
            first is star[{name!r}], first is pickle.loads(pickle.dumps(first)),
            {name!r} in dir(revl)]))
        """, ROOT / "src")
    assert got == [True] * 5


def test_an_error_is_caught_through_every_spelling():
    got = _run("""
        import revl
        try:
            revl.compile_source("fn", "x.rvl")
        except revl.RevlError as error:
            from revl.errors import RevlError
            print(json.dumps([isinstance(error, RevlError),
                              isinstance(error, revl.RevlError)]))
        """, ROOT / "src")
    assert got == [True, True]


def test_a_patch_of_the_home_module_does_not_outlive_itself():
    """First use of the public name while its home module is patched."""
    got = _run("""
        from unittest import mock
        import revl, revl.compiler
        real = revl.compiler.compile_files
        with mock.patch("revl.compiler.compile_files"):
            revl.compile_files
        print(json.dumps(revl.compile_files is real))
        """, ROOT / "src")
    assert got is True


def test_racing_threads_get_one_object():
    got = _run(f"""
        import threading, revl
        names = {sorted(PUBLIC)!r} * 4
        gate, seen, failed = threading.Barrier(len(names)), [], []
        def ask(name):
            gate.wait()
            try:
                seen.append((name, id(getattr(revl, name))))
            except BaseException as error:
                failed.append(repr(error))
        threads = [threading.Thread(target=ask, args=(n,)) for n in names]
        [t.start() for t in threads]; [t.join() for t in threads]
        print(json.dumps([failed, len(seen), len(set(seen))]))
        """, ROOT / "src")
    assert got == [[], 4 * len(PUBLIC), len(PUBLIC)]


def test_the_submodules_import_revl_used_to_leave_still_resolve():
    """`import revl; revl.parser` worked because the package imported the
    compiler. It still does, and a name that never resolved still does not."""
    got = _run("""
        import revl
        wrong = [n for n in sorted(revl._SUBMODULES, reverse=True)
                 if getattr(revl, n) is not sys.modules["revl." + n]]
        print(json.dumps([len(revl._SUBMODULES), wrong,
                          hasattr(revl, "mcp"), hasattr(revl, "no_such_name")]))
        """, ROOT / "src")
    assert got == [34, [], False, False]


def test_the_lazy_submodules_are_on_the_static_compile_graph():
    """The affected-tests selector reads import statements, and the package
    loads these by name. One missing from the graph would be a change that runs
    during a compile and selects too few tests."""
    selector = load_by_path("revl_affected_tests_4064",
                            ROOT / "tools" / "affected_tests.py")
    assert sorted(revl._SUBMODULES - selector.compile_reachable(ROOT)) == []

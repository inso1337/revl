"""issue #3899: `revl split` reports a module split instead of doing it by hand.

Given the program's files, the file to split (`--from`) and the declarations to
move (`--decls`), the command reports:

  * `closure` — the declarations in the file the selected ones transitively
    reference, which must move together;
  * `imports`/`useLines` — the names the closure needs that live in other
    program files, grouped by module, as the `use` lines the new module takes;
  * `collisions` — names the move would collide with in the merged program
    (pub names are keyed bare there, #3831).

Read-only: nothing is written. Runs through the real CLI in subprocesses plus
the report function directly on a real selfhost file.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

A = """\
use "b.rvl" { helper }

fn entry(x: Int) -> Int { return helper(x) + own(x) }
fn own(x: Int) -> Int { return x * 2 }
type Rec = { v: Int }
fn mk(x: Int) -> Rec { return { v: own(x) } }
"""

B = """\
pub fn helper(x: Int) -> Int { return x + 1 }
pub fn own(x: Int) -> Int { return x - 1 }
fn helper2() -> Int { return 0 }
pub type Shared = { s: Str }
"""


def _write(tmp_path: Path) -> tuple[Path, Path]:
    a = tmp_path / "a.rvl"
    b = tmp_path / "b.rvl"
    a.write_text(A, encoding="utf-8")
    b.write_text(B, encoding="utf-8")
    return a, b


def _split(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-m", "revl", "split", *args],
                          cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=120)


def test_closure_pulls_transitive_same_file_decls(tmp_path):
    a, b = _write(tmp_path)
    result = _split([str(a), str(b), "--from", str(a),
                     "--decls", "mk,entry", "--json"], tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    # entry -> own; mk -> own, Rec: all four must move together
    assert report["closure"] == ["Rec", "entry", "mk", "own"]
    assert report["stays"] == []
    assert report["unknown"] == []


def test_imports_are_grouped_by_module_as_use_lines(tmp_path):
    a, b = _write(tmp_path)
    result = _split([str(a), str(b), "--from", str(a),
                     "--decls", "entry", "--json"], tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    # entry references helper, declared in b.rvl
    assert report["imports"] == {str(b): ["helper"]}
    assert report["useLines"] == [f'use "{b}" {{ helper }}']
    # own is declared locally, so the closure covers it without an import
    assert "own" not in report["imports"].get(str(b), [])


def test_collisions_flag_names_declared_in_another_file(tmp_path):
    a, b = _write(tmp_path)
    result = _split([str(a), str(b), "--from", str(a), "--decls", "own",
                     "--json"], tmp_path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    # `own` is declared in a.rvl AND as a pub fn in b.rvl: moving it would
    # collide in the merged program (#3831)
    assert report["collisions"] == [
        {"name": "own", "file": str(b), "kind": "fn", "public": True}]


def test_unknown_decl_is_refused_with_exit_2(tmp_path):
    a, b = _write(tmp_path)
    result = _split([str(a), str(b), "--from", str(a), "--decls", "helper"],
                    tmp_path)
    assert result.returncode == 2
    assert "helper" in result.stderr and "not declared" in result.stderr


def test_plain_text_report(tmp_path):
    a, b = _write(tmp_path)
    result = _split([str(a), str(b), "--from", str(a), "--decls", "own"],
                    tmp_path)
    assert result.returncode == 0, result.stderr
    assert "split report" in result.stdout
    assert "collisions" in result.stdout and "own" in result.stdout


def test_real_selfhost_file_report():
    """On the real split case from #3897's aftermath: moving `emit_py_src` out
    of selfhost/emit_py.rvl reports the imports it would take from
    emit_py_core.rvl and the collision class #3831 warns about."""
    from revl.split import split_report

    files = ["selfhost/emit_py.rvl", "selfhost/emit_py_core.rvl",
             "stdlib/str.rvl", "stdlib/value.rvl", "stdlib/list.rvl",
             "stdlib/json.rvl"]
    report = split_report(files, "selfhost/emit_py.rvl", ["emit_py_src"])
    assert "emit_py_src" in report["closure"]
    assert "selfhost/emit_py_core.rvl" in report["imports"]
    assert any(report["useLines"]), "the new module needs use lines"
    # `upper` is declared both in emit_py.rvl and (pub) in stdlib/str.rvl
    collision_names = {c["name"] for c in report["collisions"]}
    assert "upper" in collision_names

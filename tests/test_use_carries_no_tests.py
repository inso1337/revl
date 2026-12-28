"""A `use` of a module carries its declarations, not its test blocks.

`b.rvl` does `use "./a.rvl" { twice }`. `a.rvl` holds a plain `test` and a
`prop test` of its own. Those tests belong to `a.rvl`'s own `revl test a.rvl`
run: the importer's checked document, its `revl test --list` and its emitted
output hold only the importer's own tests. Issue #1904 settled the same rule for
a `lifecycle test` (and a `fault test` already followed it); this extends it to
the plain and property forms, the first option of #1904's Expected section.

`revl test a.rvl b.rvl` still collects both files' tests, because both files are
roots there.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402

A = """pub fn twice(s: Str) -> Str {
  return s + s
}

test "a_plain_marker" {
  assert twice("a") == "aa"
}

prop test "a_prop_marker" (n: Int) {
  assert twice("x") == "xx"
}
"""

B = """use "./a.rvl" { twice }

test "b_own" {
  assert twice("b") == "bb"
}
"""

MARKERS = ("a_plain_marker", "a_prop_marker")


def _write(tmp_path: Path) -> None:
    (tmp_path / "a.rvl").write_text(A, encoding="utf-8")
    (tmp_path / "b.rvl").write_text(B, encoding="utf-8")


def _cli(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-m", "revl", *args],
                          cwd=str(cwd), env=env, capture_output=True, text=True)


def test_the_importer_ir_holds_only_its_own_tests():
    ir = compile_files(["b.rvl"], sources={"b.rvl": B, "a.rvl": A})
    assert [t["name"] for t in ir["tests"]] == ["b_own"]
    assert ir.get("prop_tests", []) == []
    # the declaration the importer named is still linked in
    assert [fn["name"] for fn in ir["functions"]] == ["twice"]


def test_list_on_the_importer_collects_only_its_own_tests(tmp_path):
    _write(tmp_path)
    result = _cli(tmp_path, "test", "b.rvl", "--list")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == ["b_own", "1 test(s) collected"]


def test_the_imported_module_still_collects_its_own_tests(tmp_path):
    _write(tmp_path)
    result = _cli(tmp_path, "test", "a.rvl", "--list")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [*MARKERS, "2 test(s) collected"]


def test_both_files_as_roots_collect_both_files_tests(tmp_path):
    _write(tmp_path)
    result = _cli(tmp_path, "test", "a.rvl", "b.rvl", "--list")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == ["a_plain_marker", "b_own", "a_prop_marker",
                                          "3 test(s) collected"]


def _emitted(tmp_path: Path, backend: str) -> str:
    _write(tmp_path)
    out = tmp_path / f"out_{backend}"
    result = _cli(tmp_path, "emit", "--backend", backend, "b.rvl", "-o", str(out))
    assert result.returncode == 0, result.stdout + result.stderr
    if out.is_dir():
        return "\n".join(p.read_text(encoding="utf-8", errors="replace")
                         for p in sorted(out.rglob("*")) if p.is_file())
    return out.read_text(encoding="utf-8")


def test_py_output_of_the_importer_carries_no_imported_test(tmp_path):
    text = _emitted(tmp_path, "py")
    assert "b_own" in text
    for marker in MARKERS:
        assert marker not in text


def test_rust_output_of_the_importer_carries_no_imported_test(tmp_path):
    text = _emitted(tmp_path, "rust")
    assert "b_own" in text
    for marker in MARKERS:
        assert marker not in text

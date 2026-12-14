"""Issue #3777: the self-host compiler compiles as one program.

Three emitter siblings merged while CI was off (#3639, #3622, #3621) each
exported `Ctx`, `TypeTables`, `line`, ... and compile.rvl, which uses all three
entries, stopped at

    selfhost/emit_rust_core.rvl:525: duplicate type `Ctx` (also declared in
    selfhost/emit_go_core.rvl:467)

The rule then: two modules of one program could each `pub` a name only while
at most one module imported it. Since issue #3831 a `pub` name is scoped to
the modules that import it, so sibling modules may export the same names. The
one clash left is a single file that sees two declarations under one word: a
name its `use` lists import from two modules (compiler.py::_bind_import).

The first test states that rule over the `use` graph of compile.rvl and names
the files, in well under a second; the second is the oracle, the whole-program
compile itself.
"""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

import pytest

from revl.compiler import compile_files

ROOT = Path(__file__).resolve().parents[1]
SELFHOST = ROOT / "selfhost"
ENTRY = SELFHOST / "compile.rvl"

USE_RE = re.compile(r'^use\s+"([^"]+)"\s*\{(.*?)\}', re.M | re.S)


def _uses(path: Path) -> list[tuple[Path, dict[str, str]]]:
    """(target module, {imported name: local name}) for every `use` list of
    `path`; `name as local` binds the local name."""
    out = []
    for m in USE_RE.finditer(path.read_text(encoding="utf-8")):
        target = (path.parent / m.group(1)).resolve()
        names = {}
        for item in m.group(2).replace("\n", " ").split(","):
            words = item.split()
            if words:
                names[words[0]] = words[-1]
        out.append((target, names))
    return out


def _closure(entry: Path) -> dict[Path, list[tuple[Path, dict[str, str]]]]:
    seen: dict[Path, list[tuple[Path, dict[str, str]]]] = {}
    todo = [entry.resolve()]
    while todo:
        p = todo.pop()
        if p in seen or not p.exists():
            continue
        seen[p] = _uses(p)
        todo += [t for t, _ in seen[p]]
    return seen


def _namespace(module: Path, name: str) -> str:
    """ "type" for a `pub type` of `module`, "value" for a fn or an extern."""
    text = module.read_text(encoding="utf-8") if module.exists() else ""
    return "type" if re.search(rf"^pub\s+type\s+{re.escape(name)}\b", text, re.M) else "value"


def _imported_from_two_modules(entry: Path) -> dict[tuple[str, str], list[str]]:
    """{(file, word): modules} for every word a file of `entry`'s program
    binds, in one namespace, to the declarations of two modules."""
    collisions = {}
    for module, uses in _closure(entry).items():
        bound: dict[tuple[str, str], set[Path]] = defaultdict(set)
        for target, names in uses:
            for name, local in names.items():
                bound[(local, _namespace(target, name))].add(target)
        for (local, _kind), targets in bound.items():
            if len(targets) > 1:
                collisions[(module.name, local)] = sorted(t.name for t in targets)
    return collisions


def test_no_file_of_the_selfhost_program_imports_one_name_from_two_modules():
    """No file of compile.rvl's program binds one word, in one namespace, to
    the declarations of two modules. Sibling modules may each `pub` the same
    name (issue #3831); a file that needs both gives one of them another name
    in its `use` list (`Ctx as RsCtx`)."""
    collisions = _imported_from_two_modules(ENTRY)
    assert not collisions, (
        "a file of the self-host program imports one name from two modules; "
        "the file sees both declarations and is refused (issue #3831). "
        "(file, name): imported from\n"
        + "\n".join(f"  {key}: {where}" for key, where in sorted(collisions.items()))
    )


def test_the_check_passes_sibling_exports_and_names_a_file_that_sees_both(tmp_path):
    """The shape #3777 had to rename away is allowed: two modules export
    `Ctx` and two files import one each. A file importing both is named, and
    an alias on one of them clears it."""
    (tmp_path / "go.rvl").write_text("pub type Ctx = { depth: Int }\n")
    (tmp_path / "rs.rvl").write_text("pub type Ctx = { depth: Int }\n")
    (tmp_path / "x.rvl").write_text('use "./go.rvl" { Ctx }\n')
    (tmp_path / "y.rvl").write_text('use "./rs.rvl" { Ctx }\n')
    entry = tmp_path / "main.rvl"
    entry.write_text('use "./x.rvl" { fx }\nuse "./y.rvl" { fy }\n')
    assert _imported_from_two_modules(entry) == {}
    entry.write_text('use "./go.rvl" { Ctx }\nuse "./rs.rvl" { Ctx }\n')
    assert _imported_from_two_modules(entry) == {
        ("main.rvl", "Ctx"): ["go.rvl", "rs.rvl"]}
    entry.write_text('use "./go.rvl" { Ctx }\nuse "./rs.rvl" { Ctx as RsCtx }\n')
    assert _imported_from_two_modules(entry) == {}


@pytest.mark.slow
def test_the_selfhost_compiler_compiles_as_one_program():
    """The oracle: compile_files on compile.rvl raises nothing (about 30 s)."""
    ir = compile_files([str(ENTRY)])
    assert ir

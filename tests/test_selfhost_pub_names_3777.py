"""Issue #3777: the self-host compiler compiles as one program.

A merged program keys every `pub` name bare (compiler.py::_apply_module_privacy,
lower.py::_lower_type_decls): two modules of one program may each `pub` the same
name only while at most one module imports it; a second importer and the
program is refused as a duplicate. Three emitter siblings merged while CI was
off (#3639, #3622, #3621) each exported `Ctx`, `TypeTables`, `line`, ... and
compile.rvl, which uses all three entries, stopped at

    selfhost/emit_rust_core.rvl:525: duplicate type `Ctx` (also declared in
    selfhost/emit_go_core.rvl:467)

The first test states the rule over the `use` graph of compile.rvl and names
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
PUB_RE = re.compile(r"^pub\s+(?:type|fn|extern\s+pure\s+fn|extern\s+fn)\s+([A-Za-z_][A-Za-z0-9_]*)", re.M)


def _uses(path: Path) -> list[tuple[Path, set[str]]]:
    """(target module, names imported) for every `use` of `path`."""
    out = []
    for m in USE_RE.finditer(path.read_text(encoding="utf-8")):
        target = (path.parent / m.group(1)).resolve()
        names = {n.strip() for n in m.group(2).replace("\n", " ").split(",") if n.strip()}
        out.append((target, names))
    return out


def _closure(entry: Path) -> dict[Path, list[tuple[Path, set[str]]]]:
    seen: dict[Path, list[tuple[Path, set[str]]]] = {}
    todo = [entry.resolve()]
    while todo:
        p = todo.pop()
        if p in seen or not p.exists():
            continue
        seen[p] = _uses(p)
        todo += [t for t, _ in seen[p]]
    return seen


def _rel(p: Path) -> str:
    return str(p.relative_to(ROOT))


def test_no_pub_name_of_the_selfhost_program_is_claimed_twice():
    """Every `pub` name two modules of compile.rvl's program both declare is
    imported by at most one module; a second importer is the duplicate the
    merged program refuses. Rename the helper per tier (`go_line`, `rs_line`,
    `GoCtx`, `RsCtx`) or move an identical body into emit_shared.rvl."""
    graph = _closure(ENTRY)
    declared: dict[str, list[Path]] = defaultdict(list)
    for module in graph:
        if module.parent == SELFHOST:
            for name in PUB_RE.findall(module.read_text(encoding="utf-8")):
                declared[name].append(module)
    claims: dict[str, list[str]] = defaultdict(list)
    for module, uses in graph.items():
        for target, names in uses:
            for name in names:
                if len(declared.get(name, [])) > 1 and target in declared[name]:
                    claims[name].append(f"{_rel(module)} (from {_rel(target)})")
    collisions = {
        name: (sorted(_rel(p) for p in declared[name]), sorted(claims[name]))
        for name in declared if len(claims[name]) > 1
    }
    assert not collisions, (
        "a `pub` name two self-host modules declare is imported by two modules; "
        "the merged program keys public names bare and refuses the duplicate "
        "(issue #3777). name: (declared in, imported by):\n"
        + "\n".join(f"  {n}: {d} <- {c}" for n, (d, c) in sorted(collisions.items()))
    )


@pytest.mark.slow
def test_the_selfhost_compiler_compiles_as_one_program():
    """The oracle: compile_files on compile.rvl raises nothing (about 30 s)."""
    ir = compile_files([str(ENTRY)])
    assert ir

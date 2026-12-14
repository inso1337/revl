"""Issue #3831: a `pub` name is scoped to the modules that import it.

Two modules that each export the same name could be compiled into one program
only while at most one module imported the name. A second importer, in a file
that never saw the first declaration, made the whole program a duplicate
(``duplicate type `Ctx` ``, naming the two declaring files).

Now each importing file reads the declaration it named, the declarations are
emitted renamed apart, and the refusal is kept for the one shape that is a
clash: a single file that sees both. Module privacy (G1) is unchanged.
"""

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError, compile_files  # noqa: E402
from revl.diagnostics import classify  # noqa: E402


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _compile(tmp_path, roots=("main",), **files) -> dict:
    for name, text in files.items():
        (tmp_path / f"{name}.rvl").write_text(text, encoding="utf-8")
    return compile_files([f"{root}.rvl" for root in roots])


def _refusal(tmp_path, roots=("main",), **files) -> RevlError:
    with pytest.raises(RevlError) as info:
        _compile(tmp_path, roots, **files)
    return info.value


def _run(ir: dict) -> dict:
    """The program emitted for the python tier, executed."""
    spec = importlib.util.spec_from_file_location(
        "pyemit_3831", ROOT / "backends" / "python" / "emit.py")
    emitter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(emitter)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace: dict = {}
        exec(compile(emitter.emit(ir), "program_3831.py", "exec"), namespace)
    finally:
        if previous is None:
            del sys.modules["runtime"]
        else:
            sys.modules["runtime"] = previous
    return namespace


def _fn_names(ir: dict) -> list[str]:
    return [fn["name"] for fn in ir["functions"]]


# The issue's reproduction, file for file, with a visible indent for go.
GO_CORE = (
    "pub type Ctx = { depth: Int }\n"
    'pub fn ind(n: Int) -> Str { return ">".repeat(n) }\n'
    "pub fn go_line(c: Ctx, text: Str) -> Str { return ind(c.depth).concat(text) }\n")
RS_CORE = (
    "pub type Ctx = { depth: Int }\n"
    'pub fn ind(n: Int) -> Str { return "    ".repeat(n) }\n'
    "pub fn rs_line(c: Ctx, text: Str) -> Str { return ind(c.depth).concat(text) }\n")
GO = (
    'use "./go_core.rvl" { Ctx, go_line }\n'
    "pub fn go_text(text: Str) -> Str { let c: Ctx = { depth: 1 }\n"
    "  return go_line(c, text) }\n")
RS = (
    'use "./rs_core.rvl" { Ctx, rs_line }\n'
    "pub fn rs_text(text: Str) -> Str { let c: Ctx = { depth: 1 }\n"
    "  return rs_line(c, text) }\n")
MAIN = (
    'use "./go.rvl" { go_text }\n'
    'use "./rs.rvl" { rs_text }\n'
    "pub fn both(text: Str) -> Str { return go_text(text).concat(rs_text(text)) }\n")


def test_the_issue_reproduction_compiles_and_runs(tmp_path):
    ir = _compile(tmp_path, go_core=GO_CORE, rs_core=RS_CORE, go=GO, rs=RS,
                  main=MAIN)
    assert len([name for name in ir["types"] if name.startswith("Ctx")]) == 2
    assert _run(ir)["both"]("x") == ">x    x"


def test_the_function_reproduction_compiles_and_runs(tmp_path):
    """The issue's second form: no type, and both entries import `ind`."""
    ir = _compile(
        tmp_path,
        go_fn=('pub fn ind(n: Int) -> Str { return ">".repeat(n) }\n'
               "pub fn go_line(d: Int, text: Str) -> Str { return ind(d).concat(text) }\n"),
        rs_fn=('pub fn ind(n: Int) -> Str { return "    ".repeat(n) }\n'
               "pub fn rs_line(d: Int, text: Str) -> Str { return ind(d).concat(text) }\n"),
        go=('use "./go_fn.rvl" { ind, go_line }\n'
            "pub fn go_text(text: Str) -> Str { return go_line(1, text).concat(ind(1)) }\n"),
        rs=('use "./rs_fn.rvl" { ind, rs_line }\n'
            "pub fn rs_text(text: Str) -> Str { return rs_line(1, text).concat(ind(1)) }\n"),
        main=MAIN)
    assert len([name for name in _fn_names(ir) if name.startswith("ind")]) == 2
    assert _run(ir)["both"]("x") == ">x>    x    "


@pytest.mark.parametrize(
    "backend", ["python", "typescript", "rust", "go", "java", "wasm"])
def test_every_emitter_takes_the_renamed_declarations(tmp_path, backend):
    """The declarations reach the emitters under distinct names, so none of
    them needs to know the rule. (`concat` for `repeat`: the wasm tier has no
    `repeat`.)"""
    ir = _compile(
        tmp_path,
        go_core=GO_CORE.replace('">".repeat(n)', '">".concat(n.to_str())'),
        rs_core=RS_CORE.replace('"    ".repeat(n)', '" ".concat(n.to_str())'),
        go=GO, rs=RS, main=MAIN)
    spec = importlib.util.spec_from_file_location(
        f"emit_{backend}_3831", ROOT / "backends" / backend / "emit.py")
    emitter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(emitter)
    out = emitter.emit(ir)
    text = out if isinstance(out, str) else json.dumps(out, default=str)
    assert "go_text" in text and "rs_text" in text


def test_a_file_that_imports_both_is_refused_and_told_to_alias(tmp_path):
    error = _refusal(tmp_path, go_core=GO_CORE, rs_core=RS_CORE, main=(
        'use "./go_core.rvl" { Ctx, go_line }\n'
        'use "./rs_core.rvl" { Ctx, rs_line }\n'
        "pub fn f(c: Ctx) -> Str { return go_line(c, \"x\") }\n"))
    assert error.message == (
        "`Ctx` is imported from ./go_core.rvl on line 1 and from ./rs_core.rvl "
        "on line 2; give one of them another name in its `use` list: "
        "`Ctx as OtherCtx`")
    assert error.line == 2
    assert error.filename.endswith("main.rvl")
    record = classify(error)
    assert record["code"] == "G1"
    assert record["fix"] == 'use "./rs_core.rvl" { Ctx as OtherCtx }'
    assert "`Ctx`" in record["plain"] and " as" in record["plain"]


def test_a_file_that_imports_both_functions_is_refused(tmp_path):
    error = _refusal(tmp_path, go_core=GO_CORE, rs_core=RS_CORE, main=(
        'use "./go_core.rvl" { ind }\n'
        "\n"
        'use "./rs_core.rvl" { ind }\n'
        "pub fn f() -> Str { return ind(1) }\n"))
    assert error.message == (
        "`ind` is imported from ./go_core.rvl on line 1 and from ./rs_core.rvl "
        "on line 3; give one of them another name in its `use` list: "
        "`ind as other_ind`")


def test_the_name_the_root_imports_keeps_its_spelling(tmp_path):
    """A module deeper in the program importing a same-named export of another
    module does not change the names the composition itself is written in."""
    ir = _compile(tmp_path, go_core=GO_CORE, rs_core=RS_CORE, main=(
        'use "./go_core.rvl" { Ctx, ind, go_line }\n'
        'use "./rs.rvl" { rs_text }\n'
        "pub fn f() -> Str { let c: Ctx = { depth: 2 }\n"
        "  return go_line(c, rs_text(\"x\")).concat(ind(1)) }\n"),
        rs=RS.replace("{ Ctx, rs_line }", "{ Ctx, ind, rs_line }"))
    assert "Ctx" in ir["types"] and "ind" in _fn_names(ir)
    go_line = next(fn for fn in ir["functions"] if fn["name"] == "go_line")
    assert go_line["params"][0]["type"] == "Ctx"
    assert _run(ir)["f"]() == ">>    x>"


GENERIC_A = (
    "pub type Box[T] = { item: T, tag: Str }\n"
    "pub type Shape = Dot | Line(Int)\n"
    "pub fn wrap[T](item: T) -> Box[T] { return { item: item, tag: \"a\" } }\n"
    "pub fn a_size(s: Shape) -> Int {\n"
    "  return match s { Dot => 0, Line(n) => n }\n"
    "}\n")
GENERIC_B = (
    "pub type Box[T] = { held: T }\n"
    "pub type Shape = Square(Int) | Round\n"
    "pub fn wrap[T](item: T) -> Box[T] { return { held: item } }\n"
    "pub fn b_size(s: Shape) -> Int {\n"
    "  return match s { Square(n) => n * n, Round => 1 }\n"
    "}\n")


def test_generics_records_and_variants_of_one_name_in_two_modules(tmp_path):
    ir = _compile(
        tmp_path, a=GENERIC_A, b=GENERIC_B,
        ua=('use "./a.rvl" { Box, Shape, wrap, a_size }\n'
            "pub fn from_a() -> Int {\n"
            "  let b: Box[Int] = wrap(3)\n"
            "  let s: Shape = Line(b.item)\n"
            "  let tag: Str = b.tag\n"
            "  return a_size(s) + tag.length()\n"
            "}\n"),
        ub=('use "./b.rvl" { Box, Shape, wrap, b_size }\n'
            "pub fn from_b() -> Int {\n"
            "  let b: Box[Int] = wrap(5)\n"
            "  let s: Shape = Square(b.held)\n"
            "  return b_size(s)\n"
            "}\n"),
        main=('use "./ua.rvl" { from_a }\n'
              'use "./ub.rvl" { from_b }\n'
              "pub fn total() -> Int { return from_a() + from_b() }\n"))
    assert _run(ir)["total"]() == 4 + 25


STORE = (
    "pub type Row = { id: Int, label: Str }\n"
    "service Store { fn put(row: Row) -> Str }\n")
OTHER_ROW = (
    "pub type Row = { cells: List[Int] }\n"
    "pub fn width(r: Row) -> Int { return r.cells.length() }\n")
USES_OTHER_ROW = (
    'use "./grid.rvl" { Row, width }\n'
    "pub fn three() -> Int { let r: Row = { cells: [1, 2, 3] }\n  return width(r) }\n")
STORE_COMPONENT = (
    "component Impl provides store: Store {\n"
    "  provide store {\n"
    "    fn put(row) = row.label.concat(three().to_str())\n"
    "  }\n"
    "}\n")


def test_a_name_in_a_provided_service_type_carried_with_the_service(tmp_path):
    """The service is imported on its own, so its `Row` is carried with it and
    keeps the bare spelling; the other `Row` is scoped to its importer."""
    ir = _compile(tmp_path, store=STORE, grid=OTHER_ROW, helper=USES_OTHER_ROW,
                  main=('use "./store.rvl" { Store }\n'
                        'use "./helper.rvl" { three }\n' + STORE_COMPONENT))
    assert ir["services"]["Store"]["methods"]["put"]["params"][0]["type"] == "Row"
    assert list(ir["types"]["Row"]["fields"]) == ["id", "label"]
    assert len([name for name in ir["types"] if name.startswith("Row")]) == 2


def test_a_name_in_a_provided_service_type_imported_by_name(tmp_path):
    """The composition also names `Row`, so the service's module is merged
    whole: its `Row` is the one the root imports and stays bare."""
    ir = _compile(tmp_path, store=STORE, grid=OTHER_ROW, helper=USES_OTHER_ROW,
                  main=('use "./store.rvl" { Store, Row }\n'
                        'use "./helper.rvl" { three }\n'
                        "pub fn first() -> Row { return { id: 1, label: \"a\" } }\n"
                        + STORE_COMPONENT))
    assert ir["services"]["Store"]["methods"]["put"]["params"][0]["type"] == "Row"
    assert list(ir["types"]["Row"]["fields"]) == ["id", "label"]
    width = next(fn for fn in ir["functions"] if fn["name"] == "width")
    assert width["params"][0]["type"] != "Row"


def test_two_modules_used_as_aliases_may_export_one_function_name(tmp_path):
    """`a.ind` and `b.ind` are two names to the file that writes them."""
    ir = _compile(tmp_path, go_core=GO_CORE,
                  rs=('pub fn ind(n: Int) -> Str { return "    ".repeat(n) }\n'),
                  main=('use "./go_core.rvl" as a\n'
                        'use "./rs.rvl" as b\n'
                        "pub fn f() -> Str { let x: Str = a.ind(1)\n"
                        "  let y: Str = b.ind(1)\n"
                        "  return x.concat(y) }\n"))
    assert _run(ir)["f"]() == ">    "


def test_one_declaration_imported_under_two_names(tmp_path):
    """A declaration one file aliases and another imports plainly is one
    declaration: each file reads it under the name it wrote."""
    ir = _compile(
        tmp_path, go_core=GO_CORE,
        x=('use "./go_core.rvl" { Ctx as GoCtx, ind as go_ind }\n'
           "pub fn fx() -> Str { let c: GoCtx = { depth: 1 }\n"
           "  return go_ind(c.depth) }\n"),
        y=('use "./go_core.rvl" { Ctx, ind }\n'
           "pub fn fy() -> Str { let c: Ctx = { depth: 2 }\n"
           "  return ind(c.depth) }\n"),
        main=('use "./x.rvl" { fx }\n'
              'use "./y.rvl" { fy }\n'
              "pub fn f() -> Str { return fx().concat(fy()) }\n"))
    assert _run(ir)["f"]() == ">>>"


# ------------------------------------------------- G1: privacy does not weaken

PRIVATE_A = (
    "pub fn ind(n: Int) -> Str { return \">\".repeat(n) }\n"
    "fn secret() -> Int { return 1 }\n"
    "type Hidden = { n: Int }\n")
PRIVATE_B = (
    "pub fn ind(n: Int) -> Str { return \" \".repeat(n) }\n"
    "fn secret() -> Int { return 2 }\n"
    "type Hidden = { n: Int }\n")


def _scoped_program(reader: str) -> dict:
    """Two modules whose `pub fn ind` is scoped to two importers; `reader` is
    the body of the first importer."""
    return {
        "a": PRIVATE_A, "b": PRIVATE_B,
        "x": 'use "./a.rvl" { ind }\n' + reader,
        "y": 'use "./b.rvl" { ind }\npub fn fy() -> Str { return ind(1) }\n',
        "main": ('use "./x.rvl" { fx }\n'
                 'use "./y.rvl" { fy }\n'
                 "pub fn f() -> Str { return fy() }\n"),
    }


def test_a_private_fn_is_still_refused_by_bare_name(tmp_path):
    error = _refusal(tmp_path, **_scoped_program(
        "pub fn fx() -> Int { return secret() }\n"))
    assert "`secret` is module-private in" in error.message
    assert "(G1)" in error.message


def test_a_private_fn_is_still_refused_through_an_alias(tmp_path):
    error = _refusal(
        tmp_path, a=PRIVATE_A, b=PRIVATE_B,
        main=('use "./a.rvl" as a\n'
              'use "./b.rvl" as b\n'
              "pub fn f() -> Int { return a.secret() + b.secret() }\n"))
    assert "`a.secret` is not a public function in module `a`" in error.message


def test_an_import_does_not_reach_the_other_modules_declaration(tmp_path):
    """Scoping is by the module named in the `use`: the file that imports
    a.rvl's `ind` cannot be handed b.rvl's, whose result differs."""
    ir = _compile(tmp_path, **_scoped_program(
        "pub fn fx() -> Str { return ind(1) }\n"))
    namespace = _run(ir)
    assert namespace["fx"]() == ">"
    assert namespace["fy"]() == " "


def test_a_scoped_name_is_not_reachable_without_an_import(tmp_path):
    """Neither declaration keeps the bare spelling, so a file that imports
    neither cannot name one of them by accident."""
    files = _scoped_program("pub fn fx() -> Str { return ind(1) }\n")
    files["z"] = "pub fn fz() -> Str { return ind(1) }\n"
    files["main"] = ('use "./x.rvl" { fx }\n'
                     'use "./y.rvl" { fy }\n'
                     'use "./z.rvl" { fz }\n'
                     "pub fn f() -> Str { return fz() }\n")
    error = _refusal(tmp_path, **files)
    assert "`ind` is not declared in this function" in error.message
    assert error.filename.endswith("z.rvl")


# ------------------------------------------------------------------ controls
# What the rule leaves as it was. These hold before and after the change: they
# pin the edges of the new behaviour rather than the behaviour itself.

def test_the_suggested_alias_makes_the_file_compile(tmp_path):
    ir = _compile(tmp_path, go_core=GO_CORE, rs_core=RS_CORE, main=(
        'use "./go_core.rvl" { Ctx, ind }\n'
        'use "./rs_core.rvl" { Ctx as OtherCtx, ind as other_ind }\n'
        "pub fn f() -> Str { let a: Ctx = { depth: 1 }\n"
        "  let b: OtherCtx = { depth: 1 }\n"
        "  return ind(a.depth).concat(other_ind(b.depth)) }\n"))
    assert _run(ir)["f"]() == ">    "


def test_a_type_and_a_function_of_one_name_are_not_a_clash(tmp_path):
    """Types and functions are two namespaces, as they are for declarations."""
    _compile(
        tmp_path,
        a="pub type Mark = { n: Int }\n",
        b="pub fn Mark() -> Int { return 1 }\n",
        main=('use "./a.rvl" { Mark }\n'
              'use "./b.rvl" { Mark }\n'
              "pub fn f() -> Int { let m: Mark = { n: Mark() }\n  return m.n }\n"))


def test_the_same_name_imported_twice_from_one_module_is_not_a_clash(tmp_path):
    _compile(tmp_path, go_core=GO_CORE, main=(
        'use "./go_core.rvl" { Ctx }\n'
        'use "./go_core.rvl" { Ctx, go_line }\n'
        "pub fn f(c: Ctx) -> Str { return go_line(c, \"x\") }\n"))


def test_two_roots_declaring_the_name_stay_a_duplicate(tmp_path):
    """The root files are one composition: it sees both declarations."""
    error = _refusal(tmp_path, roots=("go_core", "rs_core"),
                     go_core=GO_CORE, rs_core=RS_CORE)
    assert "duplicate type `Ctx` (also declared in go_core.rvl:1)" in error.message


def test_a_root_declaration_beside_an_import_stays_a_duplicate(tmp_path):
    """A root that imports `Ctx` while another root declares one sees both."""
    error = _refusal(
        tmp_path, roots=("main", "other"), go_core=GO_CORE,
        main=('use "./go_core.rvl" { Ctx }\n'
              "pub fn f(c: Ctx) -> Int { return c.depth }\n"),
        other="pub type Ctx = { name: Str }\n")
    assert "duplicate type `Ctx`" in error.message


def test_a_private_fn_is_still_refused_in_a_use_list(tmp_path):
    files = _scoped_program("pub fn fx() -> Int { return 1 }\n")
    files["x"] = 'use "./a.rvl" { ind, secret }\npub fn fx() -> Int { return 1 }\n'
    error = _refusal(tmp_path, **files)
    assert error.message == (
        "`secret` is module-private in `a.rvl` and cannot be imported (G1)")


def test_a_private_type_is_still_refused_in_a_use_list(tmp_path):
    files = _scoped_program("pub fn fx() -> Int { return 1 }\n")
    files["x"] = 'use "./a.rvl" { ind, Hidden }\npub fn fx() -> Int { return 1 }\n'
    error = _refusal(tmp_path, **files)
    assert error.message == (
        "`Hidden` is module-private in `a.rvl` and cannot be imported (G1)")

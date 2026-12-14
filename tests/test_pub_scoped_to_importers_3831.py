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

from revl import RevlError, compile_files, compile_source  # noqa: E402
from revl import errors as revl_errors  # noqa: E402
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
    # the whole `use` line, the list's other names kept
    assert record["fix"] == 'use "./rs_core.rvl" { Ctx as OtherCtx, rs_line }'
    assert "`Ctx`" in record["plain"] and "`as`" in record["plain"]


def test_the_suggested_name_is_one_the_file_does_not_bind(tmp_path):
    error = _refusal(tmp_path, go_core=GO_CORE, rs_core=RS_CORE, main=(
        'use "./go_core.rvl" { Ctx, go_line as OtherCtx }\n'
        'use "./rs_core.rvl" { rs_line, Ctx }\n'
        "type OtherCtx2 = { z: Int }\n"
        "pub fn f(c: Ctx) -> Int { return c.depth }\n"))
    assert error.message.endswith("`Ctx as OtherCtx3`"), error.message
    assert error.fix == 'use "./rs_core.rvl" { rs_line, Ctx as OtherCtx3 }'


def test_two_declarations_of_one_module_under_one_name_are_refused(tmp_path):
    error = _refusal(tmp_path, go_core=GO_CORE + "pub type Dtx = { q: Int }\n", main=(
        'use "./go_core.rvl" { Ctx as X }\n'
        'use "./go_core.rvl" { Dtx as X }\n'
        "pub fn f(c: X) -> Int { return 1 }\n"))
    assert error.message == (
        "`X` is imported from ./go_core.rvl on line 1 and from ./go_core.rvl "
        "on line 2; give one of them another name in its `use` list: "
        "`Dtx as OtherX`")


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


# --------------------------------- an alias is the word of the file that writes it
A_CTX = (
    "pub type Ctx = { depth: Int }\n"
    'pub fn ind(n: Int) -> Str { return ">".repeat(n) }\n')
B_CTX = (
    "pub type Ctx = { name: Str }\n"
    'pub fn ind(n: Int) -> Str { return "-".repeat(n) }\n')


def test_two_files_may_give_two_modules_declarations_one_alias(tmp_path):
    """`a.Ctx as Core` in x and `b.Ctx as Core` in y: no file sees both."""
    ir = _compile(
        tmp_path, a=A_CTX, b=B_CTX,
        x=('use "./a.rvl" { Ctx as Core, ind as line }\n'
           "pub fn fx() -> Str { let c: Core = { depth: 2 }\n"
           "  return line(c.depth) }\n"),
        y=('use "./b.rvl" { Ctx as Core, ind as line }\n'
           'pub fn fy() -> Str { let c: Core = { name: "n" }\n'
           "  return line(3).concat(c.name) }\n"),
        main=('use "./x.rvl" { fx }\n'
              'use "./y.rvl" { fy }\n'
              "pub fn f() -> Str { return fx().concat(fy()) }\n"))
    assert _run(ir)["f"]() == ">>---n"
    assert "Core" not in ir["types"] and "line" not in _fn_names(ir)


def test_an_alias_does_not_reach_into_another_file(tmp_path):
    """x calls `ind` `go_ind`. y imports `ind` plainly and has a `go_ind` of
    its own, which is no business of x's alias."""
    ir = _compile(
        tmp_path, a=A_CTX,
        x=('use "./a.rvl" { ind as go_ind, Ctx as GoCtx }\n'
           "pub fn fx() -> Str { let c: GoCtx = { depth: 1 }\n"
           "  return go_ind(c.depth) }\n"),
        y=('use "./a.rvl" { ind }\n'
           "type GoCtx = { n: Int }\n"
           'fn go_ind(n: Int) -> Str { return "y".repeat(n) }\n'
           "pub fn fy() -> Str { let c: GoCtx = { n: 2 }\n"
           "  return ind(1).concat(go_ind(c.n)) }\n"),
        main=('use "./x.rvl" { fx }\n'
              'use "./y.rvl" { fy }\n'
              "pub fn f() -> Str { return fx().concat(fy()) }\n"))
    assert _run(ir)["f"]() == ">>yy"


def test_a_file_is_told_the_name_it_wrote_not_another_files_alias(tmp_path):
    error = _refusal(
        tmp_path, a=A_CTX,
        x=('use "./a.rvl" { Ctx as GoCtx }\n'
           "pub fn fx() -> Int { let c: GoCtx = { depth: 1 }\n"
           "  return c.depth }\n"),
        y=('use "./a.rvl" { Ctx }\n'
           'pub fn fy() -> Int { let c: Ctx = { depth: "no" }\n'
           "  return c.depth }\n"),
        main=('use "./x.rvl" { fx }\n'
              'use "./y.rvl" { fy }\n'
              "pub fn f() -> Int { return fx() + fy() }\n"))
    assert "`Ctx`" in error.message and "GoCtx" not in str(error), str(error)


def test_an_alias_and_the_original_name_of_the_files_own_declaration(tmp_path):
    """The file keeps a private `Ctx` and `ind` beside the aliased imports."""
    ir = _compile(tmp_path, a=A_CTX, main=(
        'use "./a.rvl" { Ctx as Core, ind as go }\n'
        "type Ctx = { z: Int }\n"
        'fn ind(n: Int) -> Str { return "m".repeat(n) }\n'
        "pub fn f() -> Str { let c: Core = { depth: 2 }\n"
        "  let d: Ctx = { z: 1 }\n"
        "  return go(c.depth).concat(ind(d.z)) }\n"))
    assert _run(ir)["f"]() == ">>m"


# A local of the DECLARED name beside an alias of it. The alias is rewritten to
# the declaration's spelling, which no binding of the file can hold.
PAD = 'use "./a.rvl" { ind as pad }\n'


def test_a_local_of_the_declared_name_does_not_capture_the_alias(tmp_path):
    """`pad` is a.rvl's `ind`, whatever the file binds `ind` to."""
    ir = _compile(tmp_path, a=A_CTX, main=PAD + (
        'pub fn f() -> Str { let ind: (Int) -> Str = (n: Int) => "LOCAL"\n'
        "  let g: (Int) -> Str = pad\n"
        "  return g(1) }\n"))
    assert _run(ir)["f"]() == ">"


@pytest.mark.parametrize("body, call, result", [
    ("pub fn f(ind: Int) -> Str { return pad(ind) }\n", (2,), ">>"),
    ("pub fn f() -> Str { let ind: Int = 2\n  return pad(ind) }\n", (), ">>"),
    ("pub fn f() -> Str { let g: (Int) -> Str = (ind: Int) => pad(ind)\n"
     "  return g(3) }\n", (), ">>>"),
], ids=["a_parameter", "a_let", "a_lambda_parameter"])
def test_a_binding_of_the_declared_name_beside_the_alias_compiles(
        tmp_path, body, call, result):
    ir = _compile(tmp_path, a=A_CTX, main=PAD + body)
    assert _run(ir)["f"](*call) == result


# A declaration imported under an alias takes its suffixed spelling, whatever
# else the aliasing file writes: text that reads like an open `use` list
# hides no local of the declared word.
LOCAL_IND = (
    "pub fn fx() -> Str {\n"
    "%s"
    '  let ind: (Int) -> Str = (n: Int) => "LOCAL"\n'
    "  let g: (Int) -> Str = pad\n"
    "  return g(2) }\n")
ROOT_NAMES_IND = (
    'use "./a.rvl" { ind }\n'
    'use "./x.rvl" { fx }\n'
    "pub fn f() -> Str { return fx().concat(ind(1)) }\n")


@pytest.mark.parametrize("text", [
    '  // was: use "./fmt.rvl" {\n',
    '  let t: Str = """use "./fmt.rvl" {"""\n',
    '  let t: Str = `use "./fmt.rvl" {`\n',
    '  let t: Str = `${"use"} use "./fmt.rvl" {`\n',
], ids=["a_comment", "a_string", "a_template", "a_template_with_code"])
def test_text_that_looks_like_a_use_list_hides_no_binding(tmp_path, text):
    """The root names `ind`, x aliases it and binds a local `ind`: `pad`
    stays a.rvl's `ind`."""
    ir = _compile(tmp_path, a=A_CTX, main=ROOT_NAMES_IND,
                  x=PAD + LOCAL_IND % text)
    assert _run(ir)["f"]() == ">>>"
    assert "ind" not in _fn_names(ir)


def test_the_same_text_in_the_root_that_aliases_hides_no_binding(tmp_path):
    ir = _compile(tmp_path, a=A_CTX, main=(
        PAD + LOCAL_IND % '  // was: use "./fmt.rvl" {\n' +
        "pub fn f() -> Str { return fx() }\n"))
    assert _run(ir)["f"]() == ">>"


@pytest.mark.parametrize("mention", [
    "// ind is imported as pad here\n",
    'pub fn note() -> Str { return "ind" }\n',
    "pub fn note() -> Str { return `ind and more` }\n",
], ids=["a_comment", "a_string", "template_text"])
def test_an_aliased_declaration_takes_its_suffixed_spelling(tmp_path, mention):
    """The composition names `ind` and x aliases it. Whatever x writes, the
    declaration is emitted under a spelling no source binding can hold."""
    ir = _compile(tmp_path, a=A_CTX, main=ROOT_NAMES_IND,
                  x=PAD + mention + "pub fn fx() -> Str { return pad(2) }\n")
    assert _run(ir)["f"]() == ">>>"
    assert "ind" not in _fn_names(ir)


def test_the_declared_word_in_template_code_counts_as_written(tmp_path):
    ir = _compile(tmp_path, a=A_CTX, main=ROOT_NAMES_IND, x=PAD + (
        "pub fn fx() -> Str { let ind: Int = 2\n"
        "  return `${pad(ind)}` }\n"))
    assert _run(ir)["f"]() == ">>>"
    assert "ind" not in _fn_names(ir)


# A type parameter holds its word inside its declaration, whatever type of
# that name another file declares, imports or aliases.
ALIASES_CTX = (
    'use "./a.rvl" { Ctx as GoCtx }\n'
    "pub fn depth_of(c: GoCtx) -> Int { return c.depth }\n")
SAME = (
    "pub fn same[Ctx](x: Ctx) -> Ctx { let kept: Ctx = x\n"
    "  return kept }\n")


def test_a_type_parameter_of_the_declared_name_beside_the_alias(tmp_path):
    ir = _compile(tmp_path, a=A_CTX, main=(
        'use "./a.rvl" { Ctx as GoCtx }\n' + SAME +
        "pub fn f() -> Int { let c: GoCtx = { depth: 3 }\n"
        "  return same(2) + same(c).depth }\n"))
    assert _run(ir)["f"]() == 5


def test_a_type_parameter_named_like_a_type_another_file_aliases(tmp_path):
    """This file has no `use` of `Ctx` at all."""
    ir = _compile(tmp_path, a=A_CTX, x=ALIASES_CTX, main=(
        'use "./x.rvl" { depth_of }\n' + SAME +
        'pub fn f() -> Str { return same("s").concat(same(2).to_str()) }\n'))
    assert _run(ir)["f"]() == "s2"


def test_a_generic_type_whose_parameter_is_named_like_an_aliased_type(tmp_path):
    ir = _compile(tmp_path, a=A_CTX, x=ALIASES_CTX, main=(
        'use "./x.rvl" { depth_of }\n'
        "type Wrap[Ctx] = { item: Ctx }\n"
        "pub fn f() -> Int { let w: Wrap[Int] = { item: 5 }\n"
        "  return w.item }\n"))
    assert _run(ir)["f"]() == 5


RESULT_FN = "pub fn result(n: Int) -> Int { return 100 + n }\n"
AS_R = 'use "./a.rvl" { result as r }\n'


def test_an_alias_of_result_is_not_the_ensures_binder(tmp_path):
    """`result` in an `ensures` clause is the function's return value. An
    alias `r` of a.rvl's `result` stays a.rvl's function there."""
    ir = _compile(tmp_path, a=RESULT_FN, main=AS_R + (
        "pub fn fx(n: Int) -> (Int) -> Int ensures r(0) == 100 {\n"
        "  return (k: Int) => k }\n"))
    (prop,) = ir["prop_tests"]
    callee = prop["body"][-1]["expr"]["left"]["callee"]["name"]
    assert callee != "result" and callee in _fn_names(ir)
    assert _run(ir)[callee](0) == 100


def test_an_alias_of_result_in_ensures_with_an_int_return(tmp_path):
    ir = _compile(tmp_path, a=RESULT_FN, main=AS_R + (
        "pub fn fx(n: Int) -> Int ensures r(n) > 99 { return n }\n"))
    assert "result" not in _fn_names(ir)
    assert _run(ir)["fx"](5) == 5


def test_the_declared_word_is_not_bound_in_the_file_that_aliases_it(tmp_path):
    """The file names a.rvl's `ind` `pad`; `ind` itself it never imported."""
    error = _refusal(tmp_path, a=A_CTX, main=PAD + (
        "pub fn f() -> Str { return ind(2) }\n"))
    assert "`ind` is not declared in this function" in error.message
    assert classify(error)["code"] == "G1"


T_TYPE = "pub type T = { depth: Int }\n"
SAME_T = "fn same(x: T) -> T { return x }\n"


def test_an_implicit_type_parameter_named_like_the_aliased_type(tmp_path):
    """`T` in `fn same(x: T) -> T` is a type parameter: the file imports
    a.rvl's `T` only as `GoT`."""
    ir = _compile(tmp_path, a=T_TYPE, main=(
        'use "./a.rvl" { T as GoT }\n' + SAME_T +
        "pub fn f() -> Int { let c: GoT = { depth: 3 }\n"
        "  return same(2) + same(c).depth }\n"))
    assert _run(ir)["f"]() == 5


def test_an_implicit_type_parameter_in_a_file_with_no_use(tmp_path):
    ir = _compile(tmp_path, a=T_TYPE, x=(
        'use "./a.rvl" { T as GoT }\n'
        "pub fn depth_of(c: GoT) -> Int { return c.depth }\n"), main=(
        'use "./x.rvl" { depth_of }\n' + SAME_T +
        "pub fn f() -> Int { return same(2) + depth_of({ depth: 3 }) }\n"))
    assert _run(ir)["f"]() == 5


def test_a_deeper_alias_gives_what_the_composition_names_its_suffix(tmp_path):
    """The root imports `Row` plainly and names it in a service signature. A
    file deeper in the program imports the same `Row` under an alias, so the
    declaration takes its suffixed spelling, in the signature too."""
    ir = _compile(
        tmp_path, rows=ROWS,
        x=('use "./rows.rvl" { Row as ARow }\n'
           "pub fn id_of(r: ARow) -> Int { return r.id }\n"),
        main=('use "./rows.rvl" { Row }\n'
              'use "./x.rvl" { id_of }\n'
              "service S { fn put(row: Row) -> Str }\n"
              'pub fn f() -> Int { let r: Row = { id: 7, label: "l" }\n'
              "  return id_of(r) }\n"))
    spelling = ir["services"]["S"]["methods"]["put"]["params"][0]["type"]
    assert spelling.startswith("Row__m")
    assert list(ir["types"]) == [spelling]
    assert _run(ir)["f"]() == 7


def test_a_deeper_alias_whose_file_binds_the_declared_word_is_not_captured(tmp_path):
    """The same program, but the aliasing file has a local named `Row`: the
    declaration takes the per-module spelling and the program still runs."""
    ir = _compile(
        tmp_path, rows=ROWS,
        x=('use "./rows.rvl" { Row as ARow }\n'
           "pub fn id_of(r: ARow) -> Int { let Row: Int = r.id\n"
           "  return Row }\n"),
        main=('use "./rows.rvl" { Row }\n'
              'use "./x.rvl" { id_of }\n'
              "service S { fn put(row: Row) -> Str }\n"
              'pub fn f() -> Int { let r: Row = { id: 7, label: "l" }\n'
              "  return id_of(r) }\n"))
    assert "Row" not in ir["types"]
    assert _run(ir)["f"]() == 7


def test_an_aliased_type_is_still_written_bare_where_no_use_names_it(tmp_path):
    """A `pub` type only one module declares resolves by its bare word in a
    file with no `use` of it. An alias in another file does not take that
    away."""
    ir = _compile(
        tmp_path, a=A_CTX,
        x=('use "./a.rvl" { Ctx as Core }\n'
           "pub fn fx(c: Core) -> Int { return c.depth }\n"),
        main=('use "./x.rvl" { fx }\n'
              "pub fn f() -> Int { let c: Ctx = { depth: 4 }\n"
              "  return fx(c) }\n"))
    assert _run(ir)["f"]() == 4


def test_each_declaring_file_is_named_once_in_a_message(tmp_path):
    error = _refusal(tmp_path, a=A_CTX, b=B_CTX, main=(
        'use "./a.rvl" { Ctx }\n'
        'use "./b.rvl" { Ctx as BCtx }\n'
        "pub fn f(c: BCtx) -> Int { let d: Ctx = c\n"
        "  return 1 }\n"))
    assert error.message == (
        "`let d: Ctx` (declared in a.rvl) expects `Ctx`, "
        "got `Ctx` (declared in b.rvl)")


def test_the_declaring_files_of_one_compile_do_not_reach_the_next(tmp_path):
    _compile(tmp_path, go_core=GO_CORE, rs_core=RS_CORE, go=GO, rs=RS, main=MAIN)
    assert revl_errors._DECLARED_IN.get()
    compile_source("pub fn f() -> Int { return 1 }\n")
    assert revl_errors._DECLARED_IN.get() == {}


def test_two_same_named_types_in_one_message_name_their_files(tmp_path):
    error = _refusal(tmp_path, a=A_CTX, b=B_CTX, main=(
        'use "./a.rvl" { Ctx }\n'
        'use "./b.rvl" { Ctx as BCtx }\n'
        "pub fn want(c: Ctx) -> Int { return c.depth }\n"
        "pub fn f(c: BCtx) -> Int { return want(c) }\n"))
    assert error.message == (
        "argument 1 of `want(...)` expects `Ctx` (declared in a.rvl), "
        "got `Ctx` (declared in b.rvl)")


def test_an_alias_two_root_files_share_is_refused(tmp_path):
    """The root files are one composition and count as one file."""
    error = _refusal(
        tmp_path, roots=("main", "other"), a=A_CTX, b=B_CTX,
        main=('use "./a.rvl" { Ctx as Core }\n'
              "pub fn f(c: Core) -> Int { return c.depth }\n"),
        other=('use "./b.rvl" { Ctx as Core }\n'
               "pub fn g(c: Core) -> Str { return c.name }\n"))
    assert error.message == (
        "`Core` is imported from ./b.rvl on line 1 of other.rvl and from "
        "./a.rvl on line 1; give one of them another name in its `use` list: "
        "`Ctx as OtherCore`")
    assert classify(error)["code"] == "G1" and "`as`" in error.plain


def test_an_alias_another_root_file_declares_is_refused(tmp_path):
    error = _refusal(
        tmp_path, roots=("main", "other"), a=A_CTX,
        main=('use "./a.rvl" { Ctx as Core }\n'
              "pub fn f(c: Core) -> Int { return c.depth }\n"),
        other=("type Core = { z: Int }\n"
               "pub fn g(c: Core) -> Int { return c.z }\n"))
    assert error.message == (
        "`Core` is imported from ./a.rvl on line 1 and declared on line 1 of "
        "other.rvl; give the import another name in its `use` list: "
        "`Ctx as OtherCore`")
    assert classify(error)["code"] == "G1" and "`Core`" in error.plain


def test_an_alias_that_names_a_type_of_a_module_used_whole_is_refused(tmp_path):
    """A type of a module used `as` an alias is written bare, so the file
    sees it beside the import alias of the same name."""
    error = _refusal(
        tmp_path, a=A_CTX,
        m="pub type Core = { z: Int }\npub fn mk() -> Int { return 1 }\n",
        main=('use "./a.rvl" { Ctx as Core }\n'
              'use "./m.rvl" as mm\n'
              "pub fn f(c: Core) -> Int { return mm.mk() }\n"))
    assert error.message.startswith(
        "`Core` is imported from ./m.rvl on line 2 and from ./a.rvl on line 1")


# ---------------------------------- a service binds what its own module imports
ROWS = "pub type Row = { id: Int, label: Str }\n"
STORE_OF_ROWS = (
    'use "./rows.rvl" { Row }\n'
    "service Store { fn put(row: Row) -> Str }\n")


def _put_param(ir: dict) -> str:
    return ir["services"]["Store"]["methods"]["put"]["params"][0]["type"]


def test_a_service_reads_the_type_its_own_module_imported(tmp_path):
    """`store.rvl` imports `rows.rvl`'s `Row`. The composition imports only
    `Store`, and another file imports a different `Row`: `put` still takes
    the `Row` that `store.rvl` named."""
    ir = _compile(tmp_path, rows=ROWS, store=STORE_OF_ROWS, grid=OTHER_ROW,
                  helper=USES_OTHER_ROW,
                  main=('use "./store.rvl" { Store }\n'
                        'use "./helper.rvl" { three }\n' + STORE_COMPONENT))
    assert list(ir["types"][_put_param(ir)]["fields"]) == ["id", "label"]
    assert len([name for name in ir["types"] if name.startswith("Row")]) == 2


def test_a_service_reads_an_imported_type_under_its_alias(tmp_path):
    ir = _compile(tmp_path, rows=ROWS, grid=OTHER_ROW, helper=USES_OTHER_ROW,
                  store=('use "./rows.rvl" { Row as Entry }\n'
                         "service Store { fn put(row: Entry) -> Str }\n"),
                  main=('use "./store.rvl" { Store }\n'
                        'use "./helper.rvl" { three }\n' + STORE_COMPONENT))
    assert list(ir["types"][_put_param(ir)]["fields"]) == ["id", "label"]


def test_a_type_carried_with_a_service_reads_what_its_module_imported(tmp_path):
    ir = _compile(tmp_path, rows=ROWS, grid=OTHER_ROW, helper=USES_OTHER_ROW,
                  store=('use "./rows.rvl" { Row }\n'
                         "pub type Batch = { rows: List[Row] }\n"
                         "service Store { fn put(b: Batch) -> Str }\n"),
                  main=('use "./store.rvl" { Store }\n'
                        'use "./helper.rvl" { three }\n'
                        "component Impl provides store: Store {\n"
                        "  provide store {\n"
                        "    fn put(b) = three().to_str()\n"
                        "  }\n"
                        "}\n"))
    assert ir["types"]["Batch"]["fields"]["rows"] == "List[Row]"
    assert list(ir["types"]["Row"]["fields"]) == ["id", "label"]


def test_a_root_type_beside_a_carried_one_is_told_which_service_brought_it(tmp_path):
    """The composition declares a `Row` and imports only `Store`, whose
    module imported another `Row`. The carried type keeps its name, so the two
    are a duplicate. The report names a file the composition never wrote a
    `use` of, so it says which service brought the type and how to keep both."""
    main = ('use "./store.rvl" { Store }\n'
            "pub type Row = { cells: List[Int] }\n" + STORE_COMPONENT)
    error = _refusal(tmp_path, rows=ROWS, store=STORE_OF_ROWS,
                     helper="pub fn three() -> Int { return 3 }\n",
                     main='use "./helper.rvl" { three }\n' + main)
    assert "duplicate type `Row`" in error.message
    assert error.hint == (
        "service `Store` of store.rvl names the `Row` of rows.rvl, which "
        "comes with it; to keep that `Row` beside the other, import it under "
        'another name in main.rvl: `use "./rows.rvl" { Row as OtherRow }`')
    assert error.fix == 'use "./rows.rvl" { Row as OtherRow }'
    # the suggested line is enough
    ir = _compile(tmp_path, main=('use "./helper.rvl" { three }\n' + error.fix
                                  + "\n" + main))
    assert list(ir["types"]["Row"]["fields"]) == ["cells"]
    assert list(ir["types"][_put_param(ir)]["fields"]) == ["id", "label"]


@pytest.mark.parametrize("more", ["", 'use "./extra.rvl" { extra }\n'])
def test_a_service_signature_is_spelled_the_same_as_the_program_grows(tmp_path, more):
    """The service's module is merged whole here (the root imports a fn of
    it). Its signature names the `Row` it imported under the bare spelling,
    with or without an unrelated `use` in the root."""
    ir = _compile(tmp_path, rows=ROWS, grid=OTHER_ROW, helper=USES_OTHER_ROW,
                  extra="pub fn extra() -> Int { return 1 }\n",
                  store=STORE_OF_ROWS + "pub fn kept() -> Int { return 1 }\n",
                  main=(more + 'use "./store.rvl" { Store, kept }\n'
                        'use "./helper.rvl" { three }\n' + STORE_COMPONENT))
    assert _put_param(ir) == "Row"
    assert list(ir["types"]["Row"]["fields"]) == ["id", "label"]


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
    assert error.hint is None and error.fix is None


def test_two_roots_importing_the_name_are_told_which_import_to_rename(tmp_path):
    """Two root files that each import a `Ctx` stay a duplicate, and the
    report says how to keep both."""
    error = _refusal(
        tmp_path, roots=("main", "other"), go_core=GO_CORE, rs_core=RS_CORE,
        main=('use "./go_core.rvl" { Ctx, go_line }\n'
              "pub fn f(c: Ctx) -> Str { return go_line(c, \"x\") }\n"),
        other=('use "./rs_core.rvl" { Ctx, rs_line }\n'
               "pub fn g(c: Ctx) -> Str { return rs_line(c, \"x\") }\n"))
    assert "duplicate type `Ctx`" in error.message
    assert error.hint == (
        "`Ctx` is imported from ./go_core.rvl on line 1 of main.rvl and from "
        "./rs_core.rvl on line 1 of other.rvl; give one of them another name "
        "in its `use` list: `Ctx as OtherCtx`")
    assert error.fix == 'use "./rs_core.rvl" { Ctx as OtherCtx, rs_line }'


def test_a_root_declaration_beside_an_import_stays_a_duplicate(tmp_path):
    """A root that imports `Ctx` while another root declares one sees both."""
    error = _refusal(
        tmp_path, roots=("main", "other"), go_core=GO_CORE,
        main=('use "./go_core.rvl" { Ctx }\n'
              "pub fn f(c: Ctx) -> Int { return c.depth }\n"),
        other="pub type Ctx = { name: Str }\n")
    assert "duplicate type `Ctx`" in error.message
    assert error.hint == (
        "`Ctx` is imported from ./go_core.rvl on line 1 of main.rvl; give the "
        "import another name in its `use` list: `Ctx as OtherCtx`")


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

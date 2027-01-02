"""Functional record update `{r | f = e}` (docs/records.md §1–3, §6) and
block-bodied match arms (§4): parse, typecheck, refusal, and execution on the
implemented tiers.

Checked here:
  * record update parses; a literal with `|` is never misread and an update
    whose base contains `|`-free braces nests correctly;
  * the checker enforces all three type rules of §3 and refuses violations;
  * the python tier executes exactly — fresh value, original untouched;
  * the typescript tier emits the documented spread shape;
  * rust emits the struct update, wraps a keyword-named recursive field in
    Box::new (the #4515 raw-key lookup) and builds-and-runs it; java still
    refuses at emit time, naming its tier (go and wasm emit it);
  * the record update row and the prose of docs/records.md §6 match what each
    emitter does with the same program;
  * block arms parse, typecheck, and lower: the imperative subset (`var`,
    `while`, `if`, assignments) runs inside the arm and the arm still yields
    its final expression (roadmap 202); `return` and a non-expression tail
    are refused.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _load_by_path import load_by_path  # noqa: E402
from revl import RevlError, compile_source  # noqa: E402

POINT = "type Point = { x: Int, y: Int }\n"
MOVE = "fn moved(p: Point) -> Point { return { p | x = p.x + 1 } }\n"


def _err(src: str) -> str:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src)
    return str(excinfo.value)


# ---------------------------------------------------------------- parser

def test_parses_to_record_update():
    from revl.parser import ExprRecordUpdate, Parser
    prog = Parser(POINT + MOVE, "t").parse()
    ret = prog.fn_decls[0].body[0]
    node = ret.expr
    assert isinstance(node, ExprRecordUpdate)
    assert node.updates == [("x", node.updates[0][1])]


def test_record_literal_still_parses():
    ir = compile_source(POINT + "fn mk() -> Point { return { x: 1, y: 2 } }\n")
    fn = ir["functions"][0]["body"][0]["expr"]
    assert fn["kind"] == "record"


def test_update_value_may_be_nested_update():
    # nested `{...}` inside an update must not confuse the `|` lookahead
    ir = compile_source(
        POINT + "fn wrap(p: Point) -> Point { return { p | x = { p | y = 9 }.x } }\n")
    expr = ir["functions"][0]["body"][0]["expr"]
    assert expr["kind"] == "record_update"


# ---------------------------------------------------------------- checker

def test_result_type_is_base_type():
    # flows into a declared Point return without re-annotation
    compile_source(POINT + MOVE)


def test_base_must_be_record():
    msg = _err("fn bad(n: Int) -> Int { return { n | x = 1 } }")
    assert "record update requires a record type" in msg


def test_field_must_exist():
    msg = _err(POINT + "fn bad(p: Point) -> Point { return { p | z = 1 } }")
    assert "`z`, which is not a field of `Point`" in msg


def test_replacement_must_match_field_type():
    msg = _err(POINT + "fn bad(p: Point) -> Point { return { p | x = \"s\" } }")
    assert "update of field `x`" in msg or "field `x`" in msg


# ---------------------------------------------------------------- python exec

def _exec_python(src: str):
    ir = compile_source(src)
    spec = importlib.util.spec_from_file_location(
        "pyemit_record_update", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    namespace: dict = {}
    exec(compile(module.emit(ir), "record_update.py", "exec"), namespace)
    return namespace


def test_python_fresh_value_original_untouched():
    moved = _exec_python(POINT + MOVE)["moved"]
    original = {"x": 1, "y": 2}
    result = moved(original)
    assert result == {"x": 2, "y": 2}
    assert original == {"x": 1, "y": 2}


def test_python_multiple_updates_same_base():
    src = (POINT
           + "fn both(p: Point) -> Point { return { p | x = 7, y = 8 } }\n")
    assert _exec_python(src)["both"]({"x": 1, "y": 2}) == {"x": 7, "y": 8}


# ---------------------------------------------------------------- typescript

def test_typescript_emits_spread():
    sys.path.insert(0, str(ROOT / "backends" / "typescript"))
    try:
        spec = importlib.util.spec_from_file_location(
            "tsemit_record_update", ROOT / "backends" / "typescript" / "emit.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        out = module.emit(compile_source(POINT + MOVE))
    finally:
        sys.path.remove(str(ROOT / "backends" / "typescript"))
    assert "{ ...p, x:" in out


# ---------------------------------------------------------------- refusals
# wasm (#3830), go (#3889) and rust emit a record update now; they left this
# list.

@pytest.mark.parametrize("backend,tier", [
    ("java", "java"),
])
def test_deferred_tiers_refuse_naming_the_tier(backend, tier):
    sys.path.insert(0, str(ROOT / "backends" / backend))
    try:
        spec = importlib.util.spec_from_file_location(
            f"emit_ru_{backend}", ROOT / "backends" / backend / "emit.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with pytest.raises(ValueError) as excinfo:
            module.emit(compile_source(POINT + MOVE))
    finally:
        sys.path.remove(str(ROOT / "backends" / backend))
    message = str(excinfo.value)
    assert tier in message
    assert "python" in message and "typescript" in message


# ---------------------------------------------------------------- rust

RUST_RECORD_UPDATE_SRC = """\
type Point = { x: Int, y: Int }

fn swapped(p: Point) -> Point { return {p | x = p.y, y = p.x} }

test "an update copies the base and replaces the named fields" {
  let p = { x: 1, y: 2 }
  let q = {p | x = p.x + 10}
  assert q.x == 11
  assert q.y == 2
  assert p.x == 1
  assert p.y == 2
}

test "several updates read the same base" {
  let s = swapped({ x: 3, y: 4 })
  assert s.x == 4
  assert s.y == 3
}
"""


def _rust_emit(src: str) -> str:
    backend = ROOT / "backends" / "rust"
    sys.path.insert(0, str(backend))
    try:
        module = load_by_path("emit_ru_rust_exec", backend / "emit.py")
        return module.emit(compile_source(src))
    finally:
        sys.path.remove(str(backend))


def test_rust_emits_struct_update_binding_the_base_first():
    # the base is bound once before any replacement runs, and both
    # replacements read that same base (a swap, not a shift)
    out = _rust_emit(RUST_RECORD_UPDATE_SRC)
    assert "{ let _r = p.clone(); Point { x: p.y, y: p.x, .._r } }" in out, out


def test_rust_record_update_builds_and_runs():
    from revl.test import RUNNERS  # noqa: PLC0415
    ir = compile_source(RUST_RECORD_UPDATE_SRC, "record_update.rvl")
    status, message = RUNNERS["rust"](ir)
    if status == "skip":
        pytest.skip(f"rust: {message}")
    assert status == "pass", f"rust tier did not pass: {message}"
    assert RUNNERS["py"](ir)[0] == "pass"


# ------------------------------------- rust: keyword-named boxed field (#4515)

# Regression pin for the rescue merge's semantic resolution on PR #4324.
# The record_update emission must look ctx.field_is_boxed up by the RAW
# field name, like the construction site after #4515 and the read site
# already do: boxed_fields is keyed by raw (type, field) names, so a
# mangled lookup misses exactly when mangling changed the name (a Rust
# keyword). Pre-fix failure mode: the update emitted `box_: None`
# against the declared `box_: Box<Option<Node>>` and `cargo build`
# failed with E0308. Red on base: with the mangled lookup the wrap
# assertions below fail and the cargo build-and-run fails with E0308.

KEYWORD_BOXED_SRC = """\
type Node = { label: Str, box: Opt[Node] }

fn inner_label(n: Node) -> Str {
  return match n.box {
    Some(inner) => { inner.label },
    None => { "none" }
  }
}

fn rebox(n: Node, m: Node) -> Node { return { n | box = Some(m) } }

fn unbox(n: Node) -> Node { return { n | box = None } }

test "an update wraps a keyword-named boxed field" {
  let leaf = { label: "leaf", box: None }
  let root = { label: "root", box: Some(leaf) }
  let fresh = { label: "fresh", box: None }
  let moved = rebox(root, fresh)
  assert moved.label == "root"
  assert inner_label(moved) == "fresh"
}

test "an update can clear a keyword-named boxed field" {
  let leaf = { label: "leaf", box: None }
  let root = { label: "root", box: Some(leaf) }
  let cleared = unbox(root)
  assert inner_label(cleared) == "none"
}
"""

PLAIN_KEYWORD_SRC = """\
type Plain = { box: Int, label: Str }

test "a non-recursive keyword field stays unboxed" {
  let p = { box: 1, label: "p" }
  let q = { p | box = p.box + 1 }
  assert q.box == 2
  assert q.label == "p"
  assert p.box == 1
}
"""


def _rust_update_lines(out: str) -> list[str]:
    # the struct-update syntax `.._r` appears only in record_update
    # emission, so these lines cannot be masked by the construction
    # site's own Box::new wraps
    return [line for line in out.splitlines() if ".._r" in line]


def test_rust_record_update_wraps_keyword_named_boxed_field():
    out = _rust_emit(KEYWORD_BOXED_SRC)
    updates = _rust_update_lines(out)
    assert updates, out
    # the recursive keyword field `box` is declared `box_: Box<Option<Node>>`;
    # every update of it wraps in Box::new under the MANGLED name box_
    assert any("box_: Box::new(Some(" in line for line in updates), out
    assert any("box_: Box::new(None" in line for line in updates), out
    # the non-boxed `label` field is never wrapped
    assert not any("label: Box::new" in line for line in updates), out


def test_rust_record_update_nonrecursive_keyword_field_stays_unboxed():
    # control: the raw-key fix widens which lookups hit, not which edges
    # exist; a keyword-named field of a NON-recursive record stays unboxed
    out = _rust_emit(PLAIN_KEYWORD_SRC)
    updates = _rust_update_lines(out)
    assert updates, out
    assert any("box_:" in line for line in updates), out
    assert not any("Box::new(" in line for line in updates), out


def test_rust_record_update_keyword_boxed_field_builds_and_runs():
    from revl.test import RUNNERS  # noqa: PLC0415
    ir = compile_source(KEYWORD_BOXED_SRC, "record_update_keyword_boxed.rvl")
    status, message = RUNNERS["rust"](ir)
    if status == "skip":
        pytest.skip(f"rust: {message}")
    assert status == "pass", f"rust tier did not pass: {message}"
    assert RUNNERS["py"](ir)[0] == "pass"


# ---------------------------------------------- docs/records.md §6 (#4072)

TIERS = ("python", "typescript", "rust", "java", "go", "wasm")


def _section_6() -> str:
    text = (ROOT / "docs" / "records.md").read_text(encoding="utf-8")
    return text.split("\n## 6. Tier status\n", 1)[1].split("\n## 7.", 1)[0]


def _documented_row() -> dict:
    cells = {}
    header: list = []
    for line in _section_6().splitlines():
        row = [c.strip() for c in line.strip().strip("|").split("|")]
        if row[0] == "form":
            header = row[1:]
        elif row[0] == "record update":
            cells = dict(zip(header, row[1:]))
    assert tuple(cells) == TIERS, "docs/records.md §6: record update row not found"
    return cells


def _emits_record_update(tier: str) -> bool:
    backend = ROOT / "backends" / tier
    sys.path.insert(0, str(backend))
    try:
        module = load_by_path(f"emit_ru_doc_{tier}", backend / "emit.py")
        try:
            module.emit(compile_source(POINT + MOVE))
        except ValueError as exc:
            # any other failure is a broken emitter, not a documented refusal
            if "record update" not in str(exc):
                raise
            return False
        return True
    finally:
        sys.path.remove(str(backend))


@pytest.mark.parametrize("tier", TIERS)
def test_documented_tier_cell_matches_the_emitter(tier):
    cell = _documented_row()[tier]
    assert cell == "refused" or cell.startswith("✅"), cell
    emits = _emits_record_update(tier)
    assert emits == cell.startswith("✅"), (
        f"docs/records.md §6, table row `record update`, column `{tier}`: the "
        f"cell says `{cell}` but the {tier} emitter "
        f"{'emits' if emits else 'refuses'} a record update. Change the cell to "
        f"`{'✅ <how>' if emits else 'refused'}` and the tier lists in the "
        "sentence below the table and in the status line at the top.")


def test_documented_tier_lists_match_the_row():
    def names(tiers: list) -> str:
        head = ", ".join(tiers[:-1])
        return f"{head} and {tiers[-1]}" if head else "".join(tiers)

    row = _documented_row()
    emitting = names([t for t in TIERS if row[t] != "refused"])
    refusing = names([t for t in TIERS if row[t] == "refused"])
    text = (ROOT / "docs" / "records.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    status = f"record update implemented ({emitting} emitters"
    status += f"; {refusing} refuse it, §6)" if refusing else ")"
    assert status in flat, f"docs/records.md status line must say: {status}"
    section = " ".join(_section_6().split())
    assert f"Record update is emitted on {emitting}." in section, (
        f"docs/records.md §6 must say: Record update is emitted on {emitting}.")
    if refusing:
        assert f"It is refused on {refusing}." in section, (
            f"docs/records.md §6 must say: It is refused on {refusing}.")
    else:
        assert "It is refused on" not in section, (
            "every tier emits a record update: drop the refusal sentence in §6")


# ------------------------------------------------- block arms (§4, deferred)

BLOCK_ARM = ("fn f(area: Int) -> Int "
             "{ return match area { _ => { let doubled = area * 2  doubled + 1 } } }\n")


def test_block_arm_parses():
    from revl.parser import ExprBlockArm, Parser
    prog = Parser(BLOCK_ARM, "t").parse()
    arm = prog.fn_decls[0].body[0].expr.arms[0][2]
    assert isinstance(arm, ExprBlockArm)
    # the trailing `doubled + 1` is the arm's value; only the `let` precedes it
    assert [s.name for s in arm.stmts] == ["doubled"]


def test_block_arm_var_and_while_execute_and_yield_the_value():
    # roadmap 202: the imperative subset (`var`, `while`, `if`, assignments)
    # now lives inside the arm, and the arm still yields its final expression.
    src = ("fn sum_positives(xs: List[Int]) -> Int {\n"
           "  return match xs {\n"
           "    _ => {\n"
           "      var total = 0\n"
           "      var i = 0\n"
           "      while (i < xs.length) {\n"
           "        if (xs[i] > 0) { total = total + xs[i] }\n"
           "        i = i + 1\n"
           "      }\n"
           "      total\n"
           "    }\n"
           "  }\n"
           "}\n")
    sum_positives = _exec_python(src)["sum_positives"]
    assert sum_positives([3, -1, 4, -5]) == 7
    assert sum_positives([]) == 0


def test_block_arm_var_while_shape_the_item_describes():
    # the honest `Opt[List[Str]]` the item wanted instead of a `[]` sentinel:
    # a `var ps` accumulated in a `while`, wrapped `Some(ps)` as the arm value.
    src = ("fn parts_of(ft: Opt[List[Str]]) -> Opt[List[Str]] {\n"
           "  return match ft {\n"
           "    Some(xs) => {\n"
           "      var ps: List[Str] = []\n"
           "      var i = 0\n"
           "      while (i < xs.length) { ps = ps.push(xs[i])  i = i + 1 }\n"
           "      Some(ps)\n"
           "    },\n"
           "    None => None\n"
           "  }\n"
           "}\n")
    parts_of = _exec_python(src)["parts_of"]
    assert parts_of(["a", "b", "c"]) == ["a", "b", "c"]
    assert parts_of(None) is None


def test_block_arm_nested_block_arm_executes():
    # a block arm whose tail is itself a match with a block arm: the lifter
    # recurses, each level a helper fn, and both compute their value.
    src = ("fn g(o: Opt[Int]) -> Int {\n"
           "  return match o {\n"
           "    Some(n) => {\n"
           "      var r = match o { Some(m) => { var t = m * 2  t + 1 }, None => 0 }\n"
           "      r + n\n"
           "    },\n"
           "    None => -1\n"
           "  }\n"
           "}\n")
    g = _exec_python(src)["g"]
    assert g(4) == 13   # inner: 4*2+1 = 9; outer: 9 + 4
    assert g(None) == -1


def test_let_only_block_arm_still_executes():
    # the pre-existing let-only subset is preserved exactly (no behaviour change)
    assert _exec_python(BLOCK_ARM)["f"](3) == 7  # doubled 6, + 1


def test_block_arm_return_is_refused_at_parse():
    # `return` is not a block-arm statement: the arm yields its final expression,
    # and lifting would silently change a `return`'s meaning.
    with pytest.raises(RevlError) as excinfo:
        compile_source("fn f(a: Int) -> Int "
                       "{ return match a { _ => { return 2 } } }\n")
    assert "`return`" in str(excinfo.value)


def test_block_arm_must_end_in_an_expression():
    # a block whose last statement is not an expression has no value to yield
    with pytest.raises(RevlError) as excinfo:
        compile_source("fn f(a: Int) -> Int "
                       "{ return match a { _ => { var d = 2  while (d < 1) { d = d + 1 } } } }\n")
    assert "must end in an expression" in str(excinfo.value)



# --- roadmap item 71 (structural record types): an update on an anonymous
# `let`-bound literal is now field-checked against the literal's own STRUCTURAL
# shape, so the two cases that used to escape checking are refused. Pinned so
# the RESOLVED entry in docs/contract-errata.md cannot rot silently.


def test_update_on_anonymous_let_wrong_field_type_is_refused():
    # `a` is an anonymous `{ h: Str }`; replacing `h` with an Int is refused,
    # naming the field-type guarantee — the case the errata fence pinned.
    src = '''type C = { h: Str }
fn main() -> Int {
  let a = { h: "x" }
  let b = { a | h = 5 }
  assert b.h == 5
  return 0
}
'''
    with pytest.raises(RevlError) as excinfo:
        compile_source(src)
    assert "update of field `h` expects `Str`, got `Int`" in str(excinfo.value)


def test_update_on_anonymous_let_undeclared_field_is_refused():
    # adding a field the anonymous literal does not have is refused too, naming
    # the structural shape it was checked against.
    src = '''fn main() -> Int {
  let a = { h: "x" }
  let b = { a | missing = "y" }
  return 0
}
'''
    with pytest.raises(RevlError) as excinfo:
        compile_source(src)
    assert "`missing`, which is not a field of `{h: Str}`" in str(excinfo.value)


def test_update_through_a_declared_boundary_is_checked():
    src = '''type C = { h: Str }
fn bump(c: C) -> C {
  return { c | h = 5 }
}
'''
    with pytest.raises(RevlError) as excinfo:
        compile_source(src)
    assert "expects `Str`, got `Int`" in str(excinfo.value)

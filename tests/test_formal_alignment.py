"""Four fidelity gaps behind the checker-alignment buckets, and the
promotion that makes those buckets able to fire (issue #1169, F1 to F4).

`formal/harness/diff_corpus.py` ends by compiling every modeled corpus file
with the real checker and filing the pair (checker code, formal verdicts) in
a bucket. Two of those buckets, `formal-strict` (the model refuses what the
checker accepts) and `formal-found-other` (the model refuses a file the
checker refuses for an unrelated reason), were informational, and three
files sat in them for reasons that were harness defects, not findings about
revl:

  * F1: `checker_code` compiled a bare string, so any file with a `use` was
    refused before checking for lack of a module directory, and the model's
    verdict on it landed where nobody reads it (`examples/app/notes.rvl`);
  * F2: the `U` row handed the `emit` marker context to the whole argument
    subtree, so a plain method evaluated to build an emit's argument was
    modeled as "emit on a non-emission" (`NotesConsole` in the same file).
    The checker's marker covers the head call alone (issue #1175: one
    `emit` per crossing, the head's arguments lower in the enclosing mode),
    so an argument-position call carries its own `emitarg` context and is
    judged as a plain position is: a plain method there is admitted, an
    emission there is refused for its missing marker;
  * F3: a provide method emitting DIRECTLY through an emission extern
    exported the unnameable `*` on the bound side too, where the reference
    names the extern and measures it against the declared `emission[...]`
    entries (`Inner` and `AuditSink` in `examples/interpose_observe.rvl`);
  * F4: the arm chain `accept / G4 / G2,G3 / A9 / A2 / else` had nothing
    for a G5 or a G6 checker code, so `g5_undo_handle_emission.rvl` landed
    in `formal-found-other` and eleven more G5 refusals in the generic
    `out-of-fragment`. There is a G5 arm now, and a documented reason there
    is no `agree-G6` keyed on the `C` row (below); since issue #1812 the
    G6 binding refusal has its own row, `BU`.

And the promotion the first four were the precondition for: `formal-strict`
and `formal-found-other` are in `FATAL_BUCKETS`. Informational is how the
three files survived, and a bucket that cannot fire is not a gate.

And the level below that, which the F4 work could not reach: the two
`out-of-fragment-G5` / `out-of-fragment-G6` buckets record an ABSENCE, so
neither can disagree with anything and neither could fail. What is
checkable without judging their contents is MEMBERSHIP, so both are held to
`formal/out_of_fragment_ledger/`, which shrinks only: a file joining a
bucket without a record in it fails the gate, and a record no longer in its
bucket fails the gate until it is deleted. The tests at the end name the
input that makes each direction fire.

`make formal` needs a Lean toolchain; this module runs in the plain
`pytest tests/` job and pins each fix on the file that exposed it, plus the
reference behaviour each fix follows, so none of the three can quietly come
back. Its sibling `test_formal_attenuation_namespace.py` pins the `Seam`
bound case that F3 must not cost.
"""

from __future__ import annotations

import io
import re
import shutil
import sys
import warnings
from contextlib import redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from _load_by_path import load_by_path  # noqa: E402

NOTES = "examples/app/notes.rvl"
INTERPOSE = "examples/interpose_observe.rvl"

#: The two direct-extern provide methods, with the extern each emits through.
DIRECT_EXTERN_CASES = (
    ((INTERPOSE, "Inner", "inner_db", "Db", "execute"), "wire"),
    ((INTERPOSE, "AuditSink", "audit", "Audit", "record"), "log_line"),
)

#: The activation-surface twin of F2: an emitting fn evaluated to build an
#: emit's argument. Its `A` surface is the head crossing alone
#: (`lower._emit_step_caps_pairs` reads the step's target). Since issue #1427
#: the checker refuses the program, because `helper` is a second crossing under
#: one marker; the model refuses it through the `G` row, not by widening `A`.
ARG_POSITION_SOURCE = """\
service A { emission fn send(q: Str) -> Str }
extern emission fn wire(q: Str) -> Str = @py { return "row" }
fn helper(q: Str) -> Str = wire(q)
component C requires a: A {
  emit a.send(helper("x"))
}
"""

#: The four shapes the marker discipline decides (issue #1175). Each is one
#: synthetic corpus file; `b.fetch` is an emission, `x.plain` is not.
NESTED_SHAPES = {
    # a MARKED emission inside an emit head's argument list: refused outright
    "nested_emit_expression.rvl": """\
service A { emission fn send(q: Str) -> Str }
service B { emission fn fetch() -> Str }
component C requires a: A, b: B {
  emit a.send(emit b.fetch())
}
""",
    # an UNMARKED emission under an emit head: refused, one marker per crossing
    "nested_emission.rvl": """\
service A { emission fn send(q: Str) -> Str }
service B { emission fn fetch() -> Str }
component C requires a: A, b: B {
  emit a.send(b.fetch())
}
""",
    # a plain method under an emit head: admitted (NotesConsole's shape)
    "nested_plain.rvl": """\
service A { emission fn send(q: Str) -> Str }
service X { fn plain() -> Str }
component C requires a: A, x: X {
  emit a.send(x.plain())
}
""",
    # the same emission reached in PLAIN position, no emit head over it:
    # still refused, "call to emission `b.fetch` must be marked `emit`"
    "plain_position.rvl": """\
service A { emission fn send(q: Str) -> Str }
service B { emission fn fetch() -> Str }
service K { fn f() -> Str }
component C requires a: A, b: B provides k: K {
  provide k {
    fn f() {
      let r = b.fetch()
      return emit a.send(r)
    }
  }
}
""",
}

#: The reference's own statement of F3, as a refusal: the SAME direct-extern
#: shape, declared under a scope that does not name the extern.
UNDECLARED_EXTERN_SOURCE = """\
service Db { emission[other] fn execute(q: Str) -> Str }
extern emission fn wire(q: Str) -> Str = @py { return "row" }
extern emission fn other(q: Str) -> Str = @py { return "row" }
component Inner provides inner_db: Db {
  provide inner_db { fn execute(q) = emit wire(q) }
}
"""


@pytest.fixture(scope="module")
def harness():
    module = load_by_path(
        "formal_diff_corpus_alignment",
        ROOT / "formal" / "harness" / "diff_corpus.py")
    return module


@pytest.fixture(scope="module")
def exported(harness):
    """`(tsv rows, file facts, census)` for the whole corpus, exported once."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return harness.export()


@pytest.fixture(scope="module")
def rows(exported):
    return exported[0]


@pytest.fixture(scope="module")
def tsv(rows):
    return [r.split("\t") for r in rows]


@pytest.fixture(scope="module")
def verdicts(harness, tsv):
    return harness.reference_from_tsv(["\t".join(r) for r in tsv])


def _rows(tsv, kind, rel=None):
    return [r for r in tsv
            if r and r[0] == kind and (rel is None or r[1] == rel)]


def _synthetic_corpus(harness, root: Path, sources: dict[str, str]):
    """Export `sources` as the whole corpus and decide it on BOTH sides:
    the python reference always, the Lean oracle when `lake` is on PATH
    (it is on the formal gate's machines; elsewhere the gate itself is the
    Lean check). Returns `(tsv rows, reference, formal-or-None)`. The
    harness's corpus root is patched only for the export."""
    corpus = root / "corpus"
    corpus.mkdir(exist_ok=True)
    for name, text in sources.items():
        (corpus / name).write_text(text, encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(harness, "REPO", root)
        mp.setattr(harness, "CORPUS_DIRS", ("corpus",))
        rows, _facts, _census = harness.export()
    ref = harness.reference_from_tsv(rows)
    formal = None
    if shutil.which("lake") is not None:
        tsv_path = root / "corpus.tsv"
        tsv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        text = harness.run_oracle(tsv_path, root / "formal_verdicts.tsv")
        formal = harness.parse_verdicts(text)
    return [r.split("\t") for r in rows], ref, formal


@pytest.fixture(scope="module")
def nested(harness, tmp_path_factory):
    return _synthetic_corpus(harness, tmp_path_factory.mktemp("nested"),
                             NESTED_SHAPES)


# ----------------------------------------------------------- F1: the door

def test_the_bare_string_door_refuses_a_use_before_checking_anything():
    """The premise. `compile_source` on a `use`-bearing file answers a
    `REVL` about module resolution, not a verdict on the composition. If
    this stops refusing, F1 has been fixed one level down and the test
    below is measuring nothing."""
    from revl.compiler import compile_source
    from revl.errors import RevlError

    text = (ROOT / NOTES).read_text(encoding="utf-8")
    assert any(line.startswith("use ") for line in text.splitlines())
    with pytest.raises(RevlError) as excinfo:
        compile_source(text, NOTES)
    assert "`use` declarations need `modules=`" in str(excinfo.value)


def test_the_alignment_asks_the_checker_through_the_cli_door(harness):
    """The exit criterion of F1: the harness's own checker verdict on the
    file is what `revl check` says, an accept."""
    assert harness.checker_code(NOTES) == ("accept", "")


# ---------------------------------------------- F2: the marker is the head's

def test_the_marker_context_is_the_head_call_s_only(tsv):
    """`emit webui.add_entry(..., { strategy: ranking.strategy(), signals:
    ranking.signals() })`: one `emit` fact for the head, the two `Ranker`
    calls evaluated to build its argument in the `emitarg` position (admitted
    because `Ranker` declares them plain), and the two plain delegations in
    the `console` provision plain."""
    facts = {tuple(r[3:]) for r in _rows(tsv, "U", NOTES)
             if r[2] == "NotesConsole"}
    assert facts == {
        ("emit", "webui", "WebUI", "add_entry"),
        ("emitarg", "ranking", "Ranker", "strategy"),
        ("emitarg", "ranking", "Ranker", "signals"),
        ("plain", "ranking", "Ranker", "score"),
        ("plain", "ranking", "Ranker", "bump"),
    }


def test_the_reference_marker_rule_admits_the_component(verdicts):
    assert verdicts.comps[(NOTES, "NotesConsole")] == "ok"


def test_the_checker_s_marker_covers_the_head_call_alone():
    """The premise of `emitarg` (issue #1175): under an emit head a plain
    method is admitted, and an unmarked emission is refused for its missing
    marker exactly as the same emission in plain position is. The checker
    refuses it: the head's arguments lower in the enclosing mode."""
    from revl.compiler import compile_source
    from revl.diagnostics import classify
    from revl.errors import RevlError

    compile_source(NESTED_SHAPES["nested_plain.rvl"], "nested_plain.rvl")
    for name in ("nested_emission.rvl", "plain_position.rvl"):
        with pytest.raises(RevlError) as excinfo:
            compile_source(NESTED_SHAPES[name], name)
        assert classify(excinfo.value)["code"] == "G4"
        assert "call to emission `b.fetch` must be marked `emit`" in str(excinfo.value)
    with pytest.raises(RevlError) as excinfo:
        compile_source(NESTED_SHAPES["nested_emit_expression.rvl"],
                       "nested_emit_expression.rvl")
    assert classify(excinfo.value)["code"] == "G4"
    assert "one marker admits one crossing" in str(excinfo.value)


def test_the_model_judges_every_crossing_by_its_own_marker(nested):
    """Both sides, per shape: the plain method under an emit head is
    `g4=ok`, the unmarked emission under one is `g4=fail` like the
    plain-position `b.fetch()`. The U facts show WHERE: `emitarg` under the
    head, `plain` outside it; the verdict reads the declaration alone."""
    tsv, ref, formal = nested
    want = {"corpus/nested_emit_expression.rvl": "fail",
            "corpus/nested_emission.rvl": "fail",
            "corpus/nested_plain.rvl": "ok",
            "corpus/plain_position.rvl": "fail"}
    assert {rel: ref.comps[(rel, "C")] for rel in want} == want
    if formal is not None:
        assert {rel: formal.comps[(rel, "C")] for rel in want} == want
    ctx = {(r[1], r[5], r[6]): r[3] for r in _rows(tsv, "U")}
    assert ctx[("corpus/nested_emit_expression.rvl", "B", "fetch")] == "emitnested"
    assert ctx[("corpus/nested_emission.rvl", "B", "fetch")] == "emitarg"
    assert ctx[("corpus/nested_plain.rvl", "X", "plain")] == "emitarg"
    assert ctx[("corpus/plain_position.rvl", "B", "fetch")] == "plain"
    assert ctx[("corpus/plain_position.rvl", "A", "send")] == "emit"


def test_an_argument_position_call_is_not_on_the_activation_surface(
        harness, tmp_path, monkeypatch):
    """The `walk_reach` twin of the `walk_calls` leak. Under an `emit` the
    exporter switched the whole subtree to the marked region, so an
    emitting fn evaluated inside the argument list contributed `*` to the
    component's `A` surface. The reference's emit-step fold reads the head
    target only. The checker refuses the program for the unmarked nested
    crossing (issue #1427), which is the marker rule's business; the surface
    must still not count the argument."""
    from revl.compiler import compile_source
    from revl.errors import RevlError

    with pytest.raises(RevlError, match="call to emission `helper` must be marked"):
        compile_source(ARG_POSITION_SOURCE, "arg_position.rvl")
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "arg_position.rvl").write_text(ARG_POSITION_SOURCE,
                                             encoding="utf-8")
    monkeypatch.setattr(harness, "REPO", tmp_path)
    monkeypatch.setattr(harness, "CORPUS_DIRS", ("corpus",))
    rows, _facts, _census = harness.export()
    surface = {r[3] for r in (x.split("\t") for x in rows)
               if r[0] == "A" and r[2] == "C"}
    assert surface == {harness._undeclared_cap("A")}


# ------------------------------------ F3: a direct extern is nameable, once

@pytest.mark.parametrize("key, extern", DIRECT_EXTERN_CASES,
                         ids=[k[1] for k, _ in DIRECT_EXTERN_CASES])
def test_a_direct_extern_emission_names_the_extern_on_the_bound(
        tsv, key, extern):
    """`fn execute(q) = emit wire(q)` under `Db.execute` declared
    `emission[wire, ...]`: the F row's bound column (8) names `wire`, the
    way `_emitting_capabilities` seeds the reference's fixed point with the
    extern's own name. The attenuation column (7) stays the unnameable `*`:
    `_emit_step_caps_pairs` gives every non-`req` target `Cap("*")`, so the
    fold across a component edge never sees the extern's name."""
    rel, comp, pkey, svc, meth = key
    pairs = {(r[6], r[7]) for r in _rows(tsv, "F", rel)
             if (r[2], r[3], r[4], r[5]) == (comp, pkey, svc, meth)}
    assert pairs == {("*", extern)}


@pytest.mark.parametrize("key, extern", DIRECT_EXTERN_CASES,
                         ids=[k[1] for k, _ in DIRECT_EXTERN_CASES])
def test_the_direct_extern_bound_is_admitted(verdicts, key, extern):
    assert verdicts.providers[key] == "ok"


def test_the_fold_column_follows_the_reference_s_star():
    """The `cap` decision, pinned to the reference rather than asserted: a
    lowered emit step whose target is not a `req` resolves to `*` in the
    attenuation fold, whatever extern it names."""
    from revl import lower

    step = {"expr": {"kind": "fn", "name": "wire", "args": []}}
    caps = lower._emit_step_caps_pairs(step, {}, {})
    assert [c.token for c in caps] == ["*"]


def test_the_reference_measures_the_extern_by_name():
    """Non-vacuity for the bound column: the checker accepts
    `interpose_observe.rvl` because `Db.execute` names `wire`, and refuses
    the same shape under a scope that does not, naming the extern."""
    from revl.compiler import compile_files, compile_source
    from revl.diagnostics import classify
    from revl.errors import RevlError

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        compile_files([str(ROOT / INTERPOSE)])
    with pytest.raises(RevlError) as excinfo:
        compile_source(UNDECLARED_EXTERN_SOURCE, "undeclared_extern.rvl")
    info = classify(excinfo.value)
    assert (info["code"], info["category"]) == ("G4", "emission-capability")
    assert "emits through `wire`" in str(excinfo.value)


# ------------------------- F4: a G5 arm, and no G6 arm on the confinement row

#: The G5 fixture whose `undo` reaches its emission through a NAMED fn, so the
#: model's `Prog` resolves it and the `U5` row counts the registration.
G5_BY_U5 = "examples/rejections/g5_undo_fn_emission.rvl"
#: The G5 fixture the `U5` row cannot see (`undo w.task.run(...)` reads the
#: crossing off a spawn handle) but the marker rule refuses through the `G`
#: row: an unmarked call to a method the service declares `emission`. This is
#: the file that sat in `formal-found-other`.
G5_BY_G_ROW = "examples/rejections/g5_undo_handle_emission.rvl"
#: A G5 program no row sees: `undo f(key)` calls a function-typed PARAMETER,
#: so the checker refuses it as an indirection it cannot bound, and the reach
#: fold has no declaration to follow. Synthetic: since issue #1792 every G5
#: fixture in the corpus is resolved, so the out-of-fragment arm is exercised
#: by a program written here.
G5_OPAQUE_SOURCE = """\
service Cache { fn set(key: Str, f: (Str) -> Int) }
component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn set(key, f) {
      effect store.insert(key, "v")
      undo   f(key)
    }
  }
}
"""
G5_OUT_OF_PROG = "corpus/g5_undo_opaque_param.rvl"
#: The corpus's only G6-coded file.
G6 = "examples/rejections/g6_method_local_shadows_component.rvl"

#: A program the checker ACCEPTS whose `C` row nonetheless `fail`s: `Map` is a
#: host root, not a declared require, so the confinement surface reports a
#: leak. The evidence that an `agree-G6` keyed on a `C` fail could not fail.
HOST_ROOT_SOURCE = """\
service K { fn f() -> Int }
component C provides k: K {
  let store = effect Map.new() undo store.drop()
  provide k { fn f() = 1 }
}
"""


@pytest.fixture(scope="module")
def opaque(harness, tmp_path_factory):
    """`G5_OPAQUE_SOURCE` exported as a corpus of its own:
    `(root, rows, reference verdicts)`."""
    root = tmp_path_factory.mktemp("g5_opaque")
    rows, ref, _formal = _synthetic_corpus(
        harness, root, {"g5_undo_opaque_param.rvl": G5_OPAQUE_SOURCE})
    return root, ["\t".join(r) for r in rows], ref


@pytest.fixture
def align(harness, monkeypatch, tmp_path):
    """Run `checker_alignment` over ONE corpus file, with its no-manifest
    writer pointed at a scratch directory, and return
    `(non-zero bucket counts, fatal findings, the printed report)`. `repo`
    compiles the file from a synthetic corpus root instead of the tree."""
    (tmp_path / "harness" / "out").mkdir(parents=True)
    monkeypatch.setattr(harness, "FORMAL", tmp_path)

    def run(rel, verdicts, rows, repo=None):
        buf = io.StringIO()
        with redirect_stdout(buf), pytest.MonkeyPatch.context() as mp:
            if repo is not None:
                mp.setattr(harness, "REPO", repo)
            fatal = harness.checker_alignment({rel: {}}, [], verdicts, rows)
        out = buf.getvalue()
        counts = {k: int(n) for k, n in re.findall(
            r"^  ([a-zA-Z0-9-]+)\s+(\d+)(?:\s+FATAL)?$", out, re.MULTILINE)
            if int(n)}
        return counts, fatal, out
    return run


def test_the_checker_refuses_each_g5_fixture_with_code_g5(harness, opaque):
    """The premise. All three arms below are about files revl answers `G5`
    for; if one stops being a G5 the test under it is measuring nothing."""
    for rel in (G5_BY_U5, G5_BY_G_ROW):
        assert harness.checker_code(rel)[0] == "G5", rel
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(harness, "REPO", opaque[0])
        assert harness.checker_code(G5_OUT_OF_PROG)[0] == "G5"


def test_a_resolvable_undo_agrees_by_the_u5_row(align, verdicts, rows):
    counts, fatal, out = align(G5_BY_U5, verdicts, rows)
    assert counts == {"agree-G5": 1}
    assert fatal == []
    assert f"ALIGN agree-G5 via U5: {G5_BY_U5}" in out


def test_a_handle_undo_agrees_by_the_marker_row(align, verdicts, rows):
    """`undo w.task.run("bye")` is an unmarked call to an `emission` method,
    so the `G` row refuses the component even though the `U5` row counts
    nothing. This file is why the arm exists: it was `formal-found-other`,
    which is now fatal, so without the arm the gate would red."""
    counts, fatal, out = align(G5_BY_G_ROW, verdicts, rows)
    assert counts == {"agree-G5": 1}
    assert fatal == []
    assert f"ALIGN agree-G5 via G: {G5_BY_G_ROW}" in out


def test_an_undo_that_leaves_the_prog_is_out_of_fragment_not_missed(
        harness, align, opaque):
    """`missed-G5` would be a claim that the model went blind. Here the model
    has no fact at all: `f` is a function-typed parameter, not a declared fn
    or extern or a binding in view, so the reach fold has nothing to follow.
    Named, not counted, and not fatal."""
    root, rows, verdicts = opaque
    assert G5_OUT_OF_PROG not in harness.g5_files_the_prog_resolves(rows)
    counts, fatal, out = align(G5_OUT_OF_PROG, verdicts, rows, repo=root)
    assert counts == {"out-of-fragment-G5": 1}
    assert fatal == []
    assert f"ALIGN out-of-fragment-G5: {G5_OUT_OF_PROG}" in out


def test_missed_g5_is_a_gate_failure(harness):
    assert "missed-G5" in harness.FATAL_BUCKETS


def test_missed_g5_fires_when_the_prog_resolves_the_undo(
        harness, align, verdicts, rows):
    """The input that still FAILS after the arm. `g5_undo_fn_emission.rvl`
    reaches its emission through `wrap`, a declared fn whose whole callee
    closure is declared, so the `Prog` resolves the `undo` and a zero count
    is the fold going blind rather than an absent fact. Blind the `U5` row
    and the file is `missed-G5`, fatal, exactly as a `missed-G4` is."""
    assert G5_BY_U5 in harness.g5_files_the_prog_resolves(rows)
    blind = verdicts._replace(g5reg={
        k: (0 if isinstance(v, int) else v) for k, v in verdicts.g5reg.items()})
    counts, fatal, _out = align(G5_BY_U5, blind, rows)
    assert counts == {"missed-G5": 1}
    assert fatal == [f"missed-G5: {G5_BY_U5}"]


def test_the_confinement_row_fails_on_a_program_the_checker_accepts(
        harness, tmp_path_factory):
    """Why there is no `agree-G6` keyed on a `C` fail. The model's `C` row is
    the issue-276 confinement surface: a statement head whose root is not a
    declared require or require-held binding is a `fail`, and a host root
    like `Map` never is one. The checker accepts this program, so an
    agreement resting on a `C` fail would be an agreement that cannot fail."""
    from revl.compiler import compile_source

    compile_source(HOST_ROOT_SOURCE, "host_root.rvl")
    _rows, ref, _formal = _synthetic_corpus(
        harness, tmp_path_factory.mktemp("hostroot"),
        {"host_root.rvl": HOST_ROOT_SOURCE})
    assert any(x == "fail" for x in ref.confinements.values())


def test_a_g6_binding_refusal_agrees_by_the_binding_row(
        align, verdicts, rows, harness):
    """revl's G6 is purity outside effect forms and the duplicate-binding
    refusal. The file is a binding refusal, and the `BU` row (issue #1812)
    is what agrees with it: the `G` row is `ok`, and the `C` rows that do
    `fail` are about something else."""
    assert harness.checker_code(G6) == ("G6", "binding")
    assert verdicts.comps[(G6, "C")] == "ok"
    assert any(x == "fail" for k, x in verdicts.confinements.items()
               if k[0] == G6)
    assert verdicts.bindings[(G6, "C", "cache.set")] == "fail"
    counts, fatal, _out = align(G6, verdicts, rows)
    assert counts == {"agree-G6": 1}
    assert fatal == []


def _as_purity_refusal(harness, monkeypatch):
    """Report the G6 file as a PURITY refusal, the G6 category the model
    still states no rule about. No corpus file outside the parse refusals
    has one, so the arm is exercised on the one G6 file the checker sees."""
    real = harness.checker_code
    monkeypatch.setattr(harness, "checker_code", lambda rel: (
        ("G6", "purity") if rel == G6 else real(rel)))


def test_a_g6_purity_refusal_is_out_of_fragment_with_the_model_clean(
        align, verdicts, rows, harness, monkeypatch):
    """The model states nothing about purity outside an effect form, so a
    purity refusal with every row `ok` is an absence, ratcheted by name."""
    _as_purity_refusal(harness, monkeypatch)
    clean = verdicts._replace(bindings={k: "ok" for k in verdicts.bindings})
    counts, fatal, out = align(G6, clean, rows)
    assert counts == {"out-of-fragment-G6": 1}
    assert fatal == []
    assert f"ALIGN out-of-fragment-G6: {G6}" in out


# ----------------------------------- the promotion: both buckets can now fire

def test_both_informational_buckets_are_fatal(harness):
    assert {"formal-strict", "formal-found-other"} <= set(harness.FATAL_BUCKETS)


def test_a_model_refusal_on_an_accepted_file_fails_the_gate(
        align, verdicts, rows):
    """The input that still FAILS for `formal-strict`: the checker accepts
    `notes.rvl` and a model row says `fail`. Before the promotion this
    printed and returned nothing."""
    strict = verdicts._replace(
        comps={**verdicts.comps, (NOTES, "NotesConsole"): "fail"})
    counts, fatal, out = align(NOTES, strict, rows)
    assert counts == {"formal-strict": 1}
    assert fatal == [f"formal-strict: {NOTES}"]
    assert f"ALIGN formal-strict: {NOTES}" in out


def test_a_model_refusal_under_an_unmodelled_code_fails_the_gate(
        align, verdicts, rows, harness, monkeypatch):
    """The input that still FAILS for `formal-found-other`: revl refuses the
    G6 file for a rule the model does not state (purity), and a model row
    refuses it for some other reason. `out-of-fragment-G6` is only for a
    CLEAN model."""
    _as_purity_refusal(harness, monkeypatch)
    dirty = verdicts._replace(
        comps={**verdicts.comps, (G6, "C"): "fail"},
        bindings={k: "ok" for k in verdicts.bindings})
    counts, fatal, _out = align(G6, dirty, rows)
    assert counts == {"formal-found-other": 1}
    assert fatal == [f"formal-found-other: {G6}"]


# ------------------------- STATUS.md's claim is generated, not typed

@pytest.fixture(scope="module")
def status(harness, exported):
    """The census block this corpus produces, and the alignment it rests on.
    Runs the real `checker_alignment` over every modeled file (its
    no-manifest writer targets the git-ignored `formal/harness/out/`)."""
    rows, facts, census = exported
    ref = harness.reference_from_tsv(rows)
    buf = io.StringIO()
    with redirect_stdout(buf):
        fatal = harness.checker_alignment(
            facts, census["componentless"], ref, rows, census["refusals"])
    block = harness.status_block(census, facts, census["componentless"],
                                 census["refusals"], ref, harness._ALIGN)
    return (block, fatal, dict(harness._ALIGN),
            {k: list(v) for k, v in harness._ALIGN_SAMPLES.items()})


def test_the_corpus_has_no_disagreeing_bucket(status):
    """The exit criterion of the issue: with F1 to F4 in, every bucket that
    now fails the gate is empty, which is what makes the promotion a gate
    rather than a permanent red."""
    _block, fatal, align, _samples = status
    assert fatal == []
    assert {k: v for k, v in align.items() if k in
            ("formal-strict", "formal-found-other")} == {}


def test_status_md_carries_the_block_this_run_produces(harness, status):
    """The second half of the issue. `formal/STATUS.md` asserted 0 formal-
    strict and 0 formal-found-other with nothing comparing the assertion to
    the gate's output. The numbers are rendered by the run that measures
    them, and a stale checkout of the block fails here and in `make
    formal`."""
    block, _fatal, _align, _samples = status
    assert harness.sync_status(block, write=False) is None
    assert "| `formal-strict` | 0 | **FATAL** |" in block
    assert "| `formal-found-other` | 0 | **FATAL** |" in block


def test_a_stale_block_is_reported_as_drift(harness, status, tmp_path,
                                            monkeypatch):
    """The check bites. Edit the checked-in block and `sync_status` says so
    rather than agreeing; `--write-status` puts it back."""
    block, _fatal, _align, _samples = status
    copy = tmp_path / "STATUS.md"
    copy.write_text(
        harness.STATUS_PATH.read_text(encoding="utf-8").replace(
            "| `formal-strict` | 0 |", "| `formal-strict` | 7 |"),
        encoding="utf-8")
    monkeypatch.setattr(harness, "STATUS_PATH", copy)
    assert harness.sync_status(block, write=False) is not None
    assert harness.sync_status(block, write=True) is None
    assert harness.sync_status(block, write=False) is None
    assert "| `formal-strict` | 0 |" in copy.read_text(encoding="utf-8")


def test_the_block_stores_no_count_that_moves_with_the_corpus(harness, exported):
    """Issue #1768. The census totals and the informational bucket counts used
    to be rendered here, so every pull request that added a `.rvl` rewrote the
    same lines and conflicted with every other one. Driven: the block rendered
    over a corpus with more files, components, statements and agreeing files
    is the same block."""
    rows, facts, census = exported
    ref = harness.reference_from_tsv(rows)
    buf = io.StringIO()
    with redirect_stdout(buf):
        harness.checker_alignment(facts, census["componentless"], ref, rows,
                                  census["refusals"])
    align = dict(harness._ALIGN)
    block = harness.status_block(census, facts, census["componentless"],
                                 census["refusals"], ref, align)
    grown = {**census, "files": census["files"] + 7,
             "components": census["components"] + 9,
             "statements": census["statements"] + 11}
    more = dict(align)
    for k in more:
        if k.startswith("agree-") or k == "out-of-fragment":
            more[k] += 3
    assert harness.status_block(grown, {**facts, "zz/new.rvl": {}},
                                census["componentless"] + ["zz/none.rvl"],
                                census["refusals"], ref, more,
                                mismatches=4) == block
    assert f"{census['files']} .rvl files" not in block


def test_a_file_joining_a_ratcheted_bucket_fails_without_touching_the_block(
        harness, status, ledger, monkeypatch):
    """Since issue #1768 the block does not list the ratcheted buckets'
    members, so a file joining one leaves the block as it was, and two pull
    requests that each add one cannot conflict there. The check is as strict
    as before: the ratchet fails the gate on the joined file until a ledger
    record names it, and a stale block still fails `sync_status`."""
    block, _fatal, _align, samples = status
    write, check = ledger
    bucket = harness.OOF_RATCHET_BUCKETS[0]
    # Since issue #2098 emptied `out-of-fragment-witnessed` every ratcheted
    # bucket in this corpus is empty, so there is no member here to join. The
    # precondition the name needs is stated rather than read off `samples`: a
    # ledger holding one name in `bucket`, which a second name then joins.
    held = {**samples, bucket: [NEWCOMER]}
    write(held)
    joined = [*held[bucket], "zz/joined.rvl"]
    monkeypatch.setitem(harness._ALIGN_SAMPLES, bucket, joined)
    rows_block = harness.status_block({}, {}, [], {}, None, harness._ALIGN)
    assert rows_block == block
    findings = check({**held, bucket: joined})
    assert len(findings) == 1 and findings[0].startswith(f"joined {bucket}: zz/joined.rvl")
    assert harness.sync_status(block.replace("ratcheted", "informational", 1),
                               write=False) is not None


def test_two_pull_requests_that_add_files_merge_in_the_block(harness, status):
    """The exit test of issue #1768 for this file. Two pull requests each add
    a file to a different ratcheted bucket, and so (in the corpus) a file to
    the census. The block they write is the same block, since the members
    live in the ledger directory, so git merges it. The block they used to
    write also rewrote the census paragraph and the count rows, and
    conflicted."""
    from _merge_tree import git_has_merge_tree, merge  # noqa: PLC0415
    if not git_has_merge_tree():
        pytest.skip("git merge-tree --write-tree needs git 2.38")
    block, _fatal, align, samples = status
    first, second = harness.OOF_RATCHET_BUCKETS[0], harness.OOF_RATCHET_BUCKETS[-1]

    def render(extra: dict[str, str]) -> str:
        saved = {k: list(v) for k, v in harness._ALIGN_SAMPLES.items()}
        try:
            for k, rel in extra.items():
                harness._ALIGN_SAMPLES[k] = sorted(
                    list(harness._ALIGN_SAMPLES.get(k, [])) + [rel])
            return harness.status_block({}, {}, [], {}, None, harness._ALIGN)
        finally:
            harness._ALIGN_SAMPLES.clear()
            harness._ALIGN_SAMPLES.update(saved)

    def old_layout(new_block: str, components: int,
                   extra: dict[str, str]) -> str:
        # The pre-#1768 block opened with the census totals: each added file
        # moves them by its own number of components and verdicts.
        counts = {k: v for k, v in align.items()}
        for k in extra:
            counts[k] = counts.get(k, 0) + 1
        files = 590 + len(extra)
        head = (f"**{files} .rvl files -> {components} components**, and "
                f"**{components * 9} verdicts compared**.")
        rows = "\n".join(f"| `{k}` | {counts.get(k, 0)} |"
                         for k in sorted(counts))
        return f"{head}\n\n{rows}\n\n{new_block}\n"

    left = {first: "aa/left_joins.rvl"}
    right = {second: "zz/right_joins.rvl"}
    path = "formal/STATUS.md"
    base_new, left_new, right_new = render({}), render(left), render(right)
    assert base_new == block
    clean, conflicted = merge({path: base_new}, {path: left_new},
                              {path: right_new})
    assert clean, conflicted
    clean, conflicted = merge({path: old_layout(base_new, 461, {})},
                              {path: old_layout(left_new, 463, left)},
                              {path: old_layout(right_new, 464, right)})
    assert not clean and conflicted == [path], (
        "the old layout merged, so this test no longer measures the defect")


def test_a_document_with_no_markers_is_drift_too(harness, status, tmp_path,
                                                 monkeypatch):
    """Deleting the markers must not read as agreement."""
    block, _fatal, _align, _samples = status
    copy = tmp_path / "STATUS.md"
    copy.write_text("nothing generated here\n", encoding="utf-8")
    monkeypatch.setattr(harness, "STATUS_PATH", copy)
    assert harness.sync_status(block, write=False) is not None
    assert harness.sync_status(block, write=True) is not None


# ------------- the two buckets that recorded an absence, given a firing condition

#: A name that is not in the corpus, standing in for a fixture somebody adds
#: tomorrow whose `undo` the `Prog` cannot resolve.
NEWCOMER = "examples/rejections/g5_undo_method_ref_map.rvl"


@pytest.fixture
def ledger(harness, tmp_path, monkeypatch):
    """Point the ratchet at a scratch ledger and return
    `(write(samples), check(samples))`."""
    path = tmp_path / "out_of_fragment_ledger"
    monkeypatch.setattr(harness, "OOF_LEDGER_PATH", path)

    def write(samples):
        with redirect_stdout(io.StringIO()):
            harness.out_of_fragment_ratchet(samples, write=True)
        return path

    def check(samples):
        with redirect_stdout(io.StringIO()):
            return harness.out_of_fragment_ratchet(samples)
    return write, check


def test_the_committed_ledger_is_this_corpus_s_membership(harness, status):
    """The ledger in the tree names exactly the files this corpus puts in
    the two buckets. This is the assertion that turns both of them from a
    printed list into something that can be wrong."""
    _block, _fatal, _align, samples = status
    with redirect_stdout(io.StringIO()):
        assert harness.out_of_fragment_ratchet(samples) == []
    committed = harness.load_out_of_fragment_ledger()
    for bucket in harness.OOF_RATCHET_BUCKETS:
        assert committed[bucket] == sorted(samples.get(bucket, [])), bucket


def test_a_file_joining_an_out_of_fragment_bucket_fails_the_gate(
        harness, status, ledger):
    """The input that makes `out-of-fragment-G5` FAIL, which issue #1169's
    own report could not name. A new G5 fixture whose `undo` leaves the
    `Prog` lands in the bucket, the ledger does not have it, and the gate
    reds until somebody models it or writes the hole down."""
    _block, _fatal, _align, samples = status
    write, check = ledger
    # The corpus states no G5 member since issue #2098 emptied the last
    # ratcheted bucket, so the ledger the newcomer joins is seeded here.
    incumbent = "examples/rejections/g5_incumbent.rvl"
    base = {**samples, "out-of-fragment-G5": [incumbent]}
    write(base)
    assert check(base) == []
    joined = {**base,
              "out-of-fragment-G5": [incumbent, NEWCOMER]}
    findings = check(joined)
    assert findings == [f for f in findings if f.startswith(
        "joined out-of-fragment-G5: ")]
    assert len(findings) == 1 and NEWCOMER in findings[0]


def test_a_file_joining_the_g6_bucket_fails_the_gate(harness, status, ledger):
    """The same input for `out-of-fragment-G6`. The model states no rule
    about purity outside an effect form, so it cannot judge a new G6
    fixture's contents; it can still refuse to let one in unannounced."""
    _block, _fatal, _align, samples = status
    write, check = ledger
    incumbent = "examples/rejections/g6_incumbent.rvl"
    base = {**samples, "out-of-fragment-G6": [incumbent]}
    write(base)
    newcomer = "examples/rejections/g6_new_shape.rvl"
    findings = check({**base, "out-of-fragment-G6": [incumbent, newcomer]})
    assert len(findings) == 1
    assert findings[0].startswith(f"joined out-of-fragment-G6: {newcomer}")


def test_a_stale_ledger_line_fails_the_gate_and_must_be_deleted(
        harness, status, ledger):
    """The other direction, which is what makes it SHRINK-ONLY. Teach the
    `U5` fold to follow a handle and these files leave the bucket; their
    lines are then a claim that the model has no fact where it now has one,
    so each one reds until it is removed."""
    _block, _fatal, _align, samples = status
    write, check = ledger
    held = {**samples, "out-of-fragment-G5": [
        *samples.get("out-of-fragment-G5", []), NEWCOMER]}
    write(held)
    findings = check(samples)
    assert len(findings) == 1
    assert findings[0].startswith(f"left out-of-fragment-G5: {NEWCOMER}")
    write(samples)
    assert check(samples) == []


def test_a_missing_ledger_is_a_failure_not_a_pass(harness, status, ledger):
    """Deleting the ratchet must not read as nothing to check. That is the
    same failure mode as an informational bucket, spelled as a file."""
    _block, _fatal, _align, samples = status
    _write, check = ledger
    # A missing ledger is a failure only when the corpus has a member: with
    # every bucket empty, no directory IS the empty ledger. The precondition
    # this name needs — a member and no directory — is stated here.
    held = {**samples, "out-of-fragment-G5": [NEWCOMER]}
    findings = check(held)
    assert len(findings) == 1 and "is missing" in findings[0]
    # The boundary, which is why the precondition above is not optional.
    assert check(samples) == []


def test_a_ledger_with_an_unreadable_record_is_a_failure(harness, status, ledger):
    """A file that is not one record's canonical bytes at that record's own
    path is not an empty expectation; it is an unreadable ratchet. That
    covers a malformed record, a bucket the ratchet does not hold, a record
    filed at another name's path, non-canonical bytes, and a stray file."""
    _block, _fatal, _align, samples = status
    write, check = ledger
    inverse = "out-of-fragment-inverse"
    rel = "examples/rejections/x.rvl"
    target = f"{inverse}/examples/rejections/x.rvl.json"
    for name, bad in (
            (target, '["out-of-fragment-inverse", 1]\n'),
            ("out-of-fragment-nope/examples/rejections/x.rvl.json",
             '["out-of-fragment-nope", "examples/rejections/x.rvl"]\n'),
            (target, '{"out-of-fragment-inverse": []}\n'),
            (target, '["out-of-fragment-inverse", "examples/rejections/y.rvl"]\n'),
            (target, f'["{inverse}","{rel}"]\n'),
            (f"{inverse}/README.md", "notes\n")):
        path = write(samples)
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(bad, encoding="utf-8")
        findings = check(samples)
        assert len(findings) == 1 and "not a readable ledger" in findings[0], (
            name, bad, findings)
        (path / name).unlink()


def test_a_ledger_name_maps_to_one_readable_path(harness):
    """The record path mirrors the name, and a name that is not a clean
    path is escaped, so two names never share a file."""
    cases = {
        "examples/rejections/g4_undo_not_release.rvl":
            "out-of-fragment-inverse/examples/rejections/g4_undo_not_release.rvl.json",
        "a b.rvl": "out-of-fragment-inverse/_escaped/a%20b.rvl.json",
        "_escaped/x.rvl": "out-of-fragment-inverse/_escaped/_escaped%2Fx.rvl.json",
        "../x.rvl": "out-of-fragment-inverse/_escaped/..%2Fx.rvl.json",
        "a//b.rvl": "out-of-fragment-inverse/_escaped/a%2F%2Fb.rvl.json",
    }
    for rel, want in cases.items():
        assert harness.ledger_record_path("out-of-fragment-inverse", rel) == want


def test_the_committed_ledger_is_one_file_per_record(harness):
    """Every committed record is at its own path with its canonical bytes:
    the loader refuses anything else, so loading is the check."""
    root = harness.OOF_LEDGER_PATH
    doc = harness.load_out_of_fragment_ledger()
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                   if p.is_file())
    assert files == sorted(harness.ledger_files(doc))


def test_write_deletes_a_closed_record_and_its_empty_directories(
        harness, status, ledger):
    _block, _fatal, _align, samples = status
    write, check = ledger
    held = {**samples, "out-of-fragment-G5": [NEWCOMER]}
    path = write(held)
    record = path / harness.ledger_record_path("out-of-fragment-G5", NEWCOMER)
    assert record.is_file()
    write(samples)
    assert not record.exists()
    assert not (path / "out-of-fragment-G5").exists()
    assert check(samples) == []


def test_records_added_beside_each_other_merge(harness, tmp_path):
    """The property issue #1768 is about: two branches that each add a name
    to the same bucket, next to each other in sort order, merge under a plain
    3-way merge, and a branch that closes a name merges with one that adds
    the name beside it."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], env=env,
                              capture_output=True, text=True, check=True).stdout

    bucket = "out-of-fragment-inverse"

    def commit(names, message):
        harness.write_out_of_fragment_ledger({bucket: names}, repo / "ledger")
        git("add", "-A")
        git("commit", "-q", "--allow-empty", "-m", message)
        return git("rev-parse", "HEAD").strip()

    git("init", "-q", "-b", "main")
    base = commit(["a/m.rvl", "a/q.rvl"], "base")
    one = commit(["a/m.rvl", "a/n.rvl", "a/q.rvl"], "one")
    git("checkout", "-q", "--detach", base)
    other = commit(["a/m.rvl", "a/o.rvl"], "other")
    result = subprocess.run(["git", "-C", str(repo), "merge-tree",
                             "--write-tree", one, other], env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout
    tree = result.stdout.split()[0]
    listed = git("ls-tree", "-r", "--name-only", tree).split()
    assert sorted(listed) == [f"ledger/{bucket}/a/{n}.rvl.json"
                              for n in ("m", "n", "o")]


def test_show_ledger_prints_bucket_and_name_sorted(harness, status, ledger):
    _block, _fatal, _align, samples = status
    write, _check = ledger
    held = {**samples, "out-of-fragment-G5": [NEWCOMER]}
    write(held)
    shown = harness.show_ledger().splitlines()
    assert shown == sorted(shown)
    assert f"out-of-fragment-G5 {NEWCOMER}" in shown
    write({})
    assert harness.show_ledger() == "the out-of-fragment ledger is empty"


#: `show_ledger`'s answer for a ledger with no records. The committed ledger
#: is in that state since issue #2098 emptied the last ratcheted bucket.
LEDGER_EMPTY = "the out-of-fragment ledger is empty"


def test_show_ledger_is_a_read_only_flag(harness):
    """`--show-ledger` prints the committed ledger and writes nothing. The
    committed ledger holds no records since issue #2098 emptied the last
    ratcheted bucket, so the printed form is the empty-ledger sentinel; the
    lines are still sorted, still agree with the in-process `show_ledger`,
    and are still either a `bucket name` row or that one sentinel."""
    import subprocess

    before = sorted(p.as_posix() for p in (ROOT / "formal").rglob("*")
                    if "out_of_fragment_ledger" in p.as_posix())
    out = subprocess.run([sys.executable, str(ROOT / "formal" / "harness" /
                                              "diff_corpus.py"), "--show-ledger"],
                         capture_output=True, text=True, check=True, cwd=ROOT)
    lines = out.stdout.splitlines()
    assert lines == sorted(lines)
    assert lines == harness.show_ledger().splitlines()
    assert lines == [LEDGER_EMPTY] or all(
        line.split(" ", 1)[0].startswith("out-of-fragment-") for line in lines)
    after = sorted(p.as_posix() for p in (ROOT / "formal").rglob("*")
                   if "out_of_fragment_ledger" in p.as_posix())
    assert before == after


def test_the_ledger_records_names_only(harness):
    """Names, never counts or line numbers, so a `--write-ledger` under the
    3.14 developer venv and under CI's 3.11 are the same bytes (the shape
    PR #1214's construct-reach ledger settled on)."""
    doc = harness.load_out_of_fragment_ledger()
    assert set(doc) == set(harness.OOF_RATCHET_BUCKETS)
    for bucket in harness.OOF_RATCHET_BUCKETS:
        assert doc[bucket] == sorted(doc[bucket])
        for rel in doc[bucket]:
            assert isinstance(rel, str) and rel.endswith(".rvl")
            assert (ROOT / rel).is_file(), rel


def test_the_write_is_byte_stable(harness, status, ledger):
    """Two writes of the same membership are the same bytes, and the bytes
    in the tree are what this corpus writes."""
    _block, _fatal, _align, samples = status
    write, _check = ledger
    def tree(root):
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*") if p.is_file()}

    first = tree(write(samples))
    assert tree(write(samples)) == first
    assert tree(harness.OOF_LEDGER_PATH) == first


def test_the_census_writer_does_not_widen_the_ratchet(harness):
    """`--write-status` is routine; widening the set of files the model
    admits it has no fact about is not, and must not ride along on it. The
    two writers are separate flags, and only one of them touches the
    ledger."""
    source = (ROOT / "formal" / "harness" / "diff_corpus.py").read_text(
        encoding="utf-8")
    body = source.split("def write_status(", 1)[1].split("\ndef ", 1)[0]
    assert "ledger" in body
    assert "out_of_fragment_ratchet(_ALIGN_SAMPLES, write=True)" in body
    assert re.search(r'if "--write-ledger" in _argv', source)


def test_the_alignment_arms_do_not_run_the_ratchet(align, verdicts, rows):
    """The ratchet is a statement about the WHOLE corpus, so it lives in
    `main()`. Run over one file it would read every other name in the
    ledger as stale, which is why `checker_alignment` does not call it."""
    _counts, fatal, _out = align(G5_BY_U5, verdicts, rows)
    assert fatal == []


def test_the_gate_reports_the_ratchet_as_a_gate_failure(harness):
    """`main()` appends the ratchet's findings to the fatal list, so they
    print as `GATE-FAILURE` and the gate exits non-zero."""
    source = (ROOT / "formal" / "harness" / "diff_corpus.py").read_text(
        encoding="utf-8")
    body = source.split("\ndef main()", 1)[1]
    assert "fatal.extend(out_of_fragment_ratchet(_ALIGN_SAMPLES))" in body
    assert "return 1 if (mismatches or fatal) else 0" in body


def test_status_md_calls_the_two_buckets_ratcheted(harness, status):
    """The document stops saying `out-of-fragment*` is informational for the
    two that are now held to a ledger.

    The LABEL is the claim this holds. The two ratcheted COUNTS are held
    exactly, because those come from the ledger rather than from the corpus
    and the ledger only ever shrinks, so a closed hole has to be read in this
    diff. The plain bucket's count is not: it is a census of the corpus and it
    moves whenever a `.rvl` file lands anywhere in the tree.

    Pinning that census here is how this test reached main red. `38` was
    written when the corpus was 470 files; six files landed, the census read
    40, and a test whose subject is a word failed on a number that no change
    to the ratchet can move. `STATUS.md` is generated, so the block already
    follows the corpus on its own; this asserts the part of it that a
    regeneration cannot repair.
    """
    block, _fatal, _align, _samples = status
    ledger = harness.load_out_of_fragment_ledger()
    # Since issue #1768 a ratcheted row carries neither a count nor its
    # members: the block points at the ledger directory and `--show-ledger`.
    for bucket in harness.OOF_RATCHET_BUCKETS:
        assert f"| `{bucket}` | in the ledger | ratcheted |" in block
        for rel in ledger[bucket]:
            assert f"`{rel}`" not in block
    assert "--show-ledger" in block
    # Since issue #1768 the plain bucket's count is not in the block at all:
    # the gate prints it, and a stored census count is what made every pull
    # request that added a `.rvl` conflict here.
    assert re.search(
        r"^\| `out-of-fragment` \| printed by the gate \| informational \|$",
        block, re.M), block
    assert "`formal/out_of_fragment_ledger/<bucket>/`" in block


# ------------------------- a bracket under an `if` arm of a method (#3339)

#: The corpus file the checker refuses for a witnessed site `undo` under an
#: `if` arm. It was `missed-G4`: the arm's bracket had no site row.
ARM_FIXTURE = ("tests/fixtures/effect_statement_rules/"
               "g4_witnessed_site_undo_in_arm.rvl")

_WITNESSED_HEAD = """\
type E = { code: Str }
extern pure fn unput(k: Str) -> Unit = @py {
    return
}
extern witnessed[store] fn put_w(k: Str) -> Result[Str, E]
  undo unput(result) = @py {
    return Ok(k)
}
service W { emission fn put(k: Str) }
component C provides w: W {
  provide w { fn put(k) {
"""

#: The shapes around the corpus file: the `else` arm, an arm of a nested `if`,
#: the admitted twin (no site `undo`) in that same nested arm, and an arm
#: bracket whose inverse reaches an emission through a fn (the G5 shape of
#: `examples/rejections/g5_undo_fn_emission.rvl`, moved under an `else`).
ARM_ELSE = "corpus/g4_witnessed_site_undo_else_arm.rvl"
ARM_NESTED = "corpus/g4_witnessed_site_undo_nested_arm.rvl"
ARM_OK = "corpus/ok_witnessed_effect_nested_arm.rvl"
ARM_G5 = "corpus/g5_undo_fn_emission_in_arm.rvl"
ARM_SHAPES = {
    "g4_witnessed_site_undo_else_arm.rvl": _WITNESSED_HEAD + """\
      if (k != "") {
        let z = 1
      } else {
        effect put_w(k) undo unput(k)
      }
  } }
}
""",
    "g4_witnessed_site_undo_nested_arm.rvl": _WITNESSED_HEAD + """\
      if (k != "") {
        if (k != "x") {
          let z = 1
        } else {
          effect put_w(k) undo unput(k)
        }
      }
  } }
}
""",
    "ok_witnessed_effect_nested_arm.rvl": _WITNESSED_HEAD + """\
      if (k != "") {
        if (k != "x") {
          let z = 1
        } else {
          effect put_w(k)
        }
      }
  } }
}
""",
    "g5_undo_fn_emission_in_arm.rvl": """\
extern emission fn send(x: Str) -> Int = @py { return 1 }

fn wrap(x: Str) -> Int { return send(x) }

service Cache { emission fn set(key: Str) }

component C provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn set(key) {
      if (key != "") {
        let z = 1
      } else {
        effect store.insert(key, "v")
        undo   wrap(key)
      }
    }
  }
}
""",
}


@pytest.fixture(scope="module")
def arms(harness, tmp_path_factory):
    """`ARM_SHAPES` exported as a corpus of its own:
    `(root, rows, reference verdicts, formal verdicts or None)`."""
    root = tmp_path_factory.mktemp("arms")
    rows, ref, formal = _synthetic_corpus(harness, root, ARM_SHAPES)
    return root, rows, ref, formal


def test_the_checker_decides_each_arm_shape_as_the_tests_below_assume(
        harness, arms):
    """The premise. If the checker stops refusing a shape, or refuses it under
    another rule, the test under it is measuring nothing."""
    assert harness.checker_code(ARM_FIXTURE) == ("G4", "witnessed")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(harness, "REPO", arms[0])
        assert harness.checker_code(ARM_ELSE) == ("G4", "witnessed")
        assert harness.checker_code(ARM_NESTED) == ("G4", "witnessed")
        assert harness.checker_code(ARM_OK) == ("accept", "")
        assert harness.checker_code(ARM_G5)[0] == "G5"


def test_the_corpus_arm_fixture_agrees_with_the_checker(align, verdicts, rows):
    """The file that was `missed-G4`: the model now refuses what the checker
    refuses, by the `SW` row of the arm's own site."""
    counts, fatal, _out = align(ARM_FIXTURE, verdicts, rows)
    assert counts == {"agree-G4": 1}
    assert fatal == []
    sites = [x for k, x in verdicts.sw.items() if k[0] == ARM_FIXTURE]
    assert sites == ["fail"]


def test_a_bracket_under_an_arm_has_a_site_row_of_its_own(arms):
    """One `effect` term per arm bracket, after the `if` statement's own
    `raw` term, and the `SW` row built from it: the site's head, its
    classification and the `undo` the site spells."""
    _root, tsv, _ref, _formal = arms
    for rel, undo in ((ARM_ELSE, "unput"), (ARM_NESTED, "unput"),
                      (ARM_OK, "")):
        terms = [(r[3], r[4], r[5], r[6]) for r in _rows(tsv, "I", rel)]
        heads = "put_w,unput" if undo else "put_w"
        assert terms == [("0", "raw", heads, ""),
                         ("1", "effect", "put_w", undo)], rel
        assert [r[3:] for r in _rows(tsv, "SW", rel)] == [
            ["1", "put_w", "witnessed", undo]], rel


def test_a_witnessed_site_undo_under_any_arm_agrees(align, arms):
    """`else` and a nested arm are decided as the `if` arm is, on both sides
    of the rule: the site `undo` is refused and the twin without one is
    admitted, so the row is not refusing every bracket it finds in an arm."""
    root, tsv, ref, formal = arms
    rows = ["\t".join(r) for r in tsv]
    for rel, bucket, site in ((ARM_ELSE, "agree-G4", "fail"),
                              (ARM_NESTED, "agree-G4", "fail"),
                              (ARM_OK, "agree-accept", "ok")):
        assert ref.sw[(rel, "C", "1")] == site, rel
        if formal is not None:
            # the Lean oracle prints the same verdict for the row
            assert formal.sw[(rel, "C", "1")] == site, rel
        counts, fatal, _out = align(rel, ref, rows, repo=root)
        assert counts == {bucket: 1}, rel
        assert fatal == []


def test_an_arm_inverse_that_reaches_an_emission_agrees_by_the_u5_row(
        align, arms):
    """The arm's bracket registers its inverse, so the teardown rule reads
    it: the `U5` row counts the crossing `wrap -> send`, as it does for the
    same bracket at the method's top level."""
    root, tsv, ref, _formal = arms
    rows = ["\t".join(r) for r in tsv]
    assert [(r[3], r[4], r[5], r[6]) for r in _rows(tsv, "I", ARM_G5)] == [
        ("0", "effect", "Map.new", "store.drop"),
        ("1", "raw", "store.insert,wrap", ""),
        ("2", "effect", "store.insert", "wrap")]
    assert ref.g5reg[(ARM_G5, "C", "2")] == 1
    counts, fatal, out = align(ARM_G5, ref, rows, repo=root)
    assert counts == {"agree-G5": 1}
    assert fatal == []
    assert f"ALIGN agree-G5 via U5: {ARM_G5}" in out


def test_the_arm_walk_stops_where_the_checker_s_does(harness, tmp_path):
    """A bracket in a loop body, and a `verified` one under an arm, are
    refused by the checker before it reaches the site, with a refusal that
    carries no guarantee code, so the exporter gives neither a site row: a
    row there would be a verdict on a site the checker never judged."""
    sources = {
        "witnessed_in_while_in_if.rvl": _WITNESSED_HEAD + """\
      if (k != "") {
        while (k != "") {
          effect put_w(k) undo unput(k)
        }
      }
  } }
}
""",
        "verified_witnessed_in_if.rvl": _WITNESSED_HEAD + """\
      if (k != "") {
        verified effect put_w(k) undo unput(k)
      }
  } }
}
""",
    }
    tsv, _ref, _formal = _synthetic_corpus(harness, tmp_path, sources)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(harness, "REPO", tmp_path)
        for name in sources:
            assert harness.checker_code(f"corpus/{name}") == (
                "REVL", "check"), name
    assert _rows(tsv, "SW") == []
    assert [r[4] for r in _rows(tsv, "I")] == ["raw", "raw"]

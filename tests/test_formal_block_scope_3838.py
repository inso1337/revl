"""G1 block scope and the G4 acquire-position row (issue #3838).

PR #3986 added two corpus fixtures whose refusals the formal model could not
see, and both sat in unconditionally-fatal buckets:

* `g1_witnessed_let_effect_read_after_if.rvl` reads a witnessed let-effect
  bind after the `if` arm that bound it closed. The checker refuses G1
  ("`r` is not a declared requirement of C") because name resolution is
  sequential and block-scoped; the model read binding per SCOPE with nested
  blocks included, so the row said ok and the bucket was `missed-G1`.
* `g4_acquire_let_effect_in_method.rvl` binds an `acquire` extern in a
  provide-method body. The checker refuses G4/`acquire` ("only `spawn` may
  be acquired inside a provide-method body"); no model row covered that
  position rule, so the bucket was `missed-G4`.

The model now folds each scope's `GEV` event stream (block scope) for G1 and
decides the acquire-position rule over the `GAP` bind-site facts for G4
(`RevL.G1Access.scopeEventsB`, `RevL.G4AcquirePosition.acquirePositionB`).
This module pins both halves: the checker's verdicts on the shapes (the
premise), the exported facts, the reference's agreement with the checker on
every shape, the two fixtures filing under `agree-G1`/`agree-G4`, the arms
biting when blinded, and the Lean oracle agreeing with the reference.

This module runs in the plain `pytest tests/` job. The Lean half is checked
here when `lake` is on PATH, and by `make formal` always.
"""

from __future__ import annotations

import io
import shutil
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from _load_by_path import load_by_path  # noqa: E402

G1_FIXTURE = ("tests/fixtures/effect_statement_rules/"
              "g1_witnessed_let_effect_read_after_if.rvl")
G4_FIXTURE = ("tests/fixtures/effect_statement_rules/"
              "g4_acquire_let_effect_in_method.rvl")
OK_WITNESSED = ("tests/fixtures/effect_statement_rules/"
                "ok_witnessed_let_effect_in_method.rvl")
OK_HOST_RESULT = ("tests/fixtures/effect_statement_rules/"
                  "ok_let_effect_in_method_if.rvl")

#: Plain-let shapes: the method returns Int, so an admitted shape typechecks.
PLAIN_HEAD = """\
service R { fn get(k: Str) -> Int }
service W { emission fn put(k: Str) -> Int }
component C provides w: W {
  provide w { fn put(k) {
"""
PLAIN_TAIL = """\
  } }
}
"""

#: The extern shapes: an `acquire` extern, a `witnessed` extern, a host Map.
EXT_HEAD = """\
type E = { code: Str }
type H = { fd: Int }
extern pure fn unput(k: Str) -> Unit = @py {
    return
}
extern pure fn close_h(h: H) -> Unit = @py {
    return
}
extern witnessed[store] fn put_w(k: Str) -> Result[Str, E]
  undo unput(result) = @py {
    return Ok(k)
}
extern acquire fn open_h(k: Str) -> H undo close_h(result) = @py {
    return {"fd": 1}
}
service W { emission fn put(k: Str) -> Int }
service Task { emission[net] fn go() -> Int }
component Worker provides task: Task {
  provide task { fn go() = 0 }
}
component C provides w: W {
  provide w { fn put(k) {
"""
EXT_TAIL = """\
  } }
}
"""

#: Each shape with the checker's verdict: the code it refuses with, or
#: "accept". The G1 shapes use PLAIN_HEAD, the acquire shapes EXT_HEAD.
SHAPES = {
    # block scope: a bind inside an `if` arm, read after the arm closed
    "arm_bind_read_after": (PLAIN_HEAD, """\
      if (k != "") {
        let r = 1
      }
      return r
""", PLAIN_TAIL, "G1"),
    # the admitted twin: the same bind read inside the same arm
    "arm_bind_read_inside": (PLAIN_HEAD, """\
      if (k != "") {
        let r = 1
        return r
      }
      return 0
""", PLAIN_TAIL, "accept"),
    # a use before its binding in the same block
    "use_before_bind": (PLAIN_HEAD, """\
      let q = r
      let r = 1
      return q
""", PLAIN_TAIL, "G1"),
    # a top-level bind read later inside a nested block
    "top_bind_read_nested": (PLAIN_HEAD, """\
      let r = 1
      if (k != "") {
        return r
      }
      return 0
""", PLAIN_TAIL, "accept"),
    # a bind in one arm read in the sibling arm
    "sibling_arms": (PLAIN_HEAD, """\
      if (k != "") {
        let r = 1
      } else {
        return r
      }
      return 0
""", PLAIN_TAIL, "G1"),
    # a declared requirement admits the read after the arm (call head)
    "declared_read_after_arm": ("""\
service R { fn get(k: Str) -> Int }
service W { emission fn put(k: Str) -> Int }
component C requires r: R provides w: W {
  provide w { fn put(k) {
""", """\
      if (k != "") {
        let r = 1
      }
      return r.get(k)
""", PLAIN_TAIL, "accept"),
    # acquire position: an `acquire` extern bound in a provide method
    "acquire_bind_in_method": (EXT_HEAD, """\
      let h = effect open_h(k)
      return h.fd
""", EXT_TAIL, "G4"),
    # the issue-#3838 lift: a `witnessed` extern bound there
    "witnessed_bind_in_method": (EXT_HEAD, """\
      let r = effect put_w(k)
      return 0
""", EXT_TAIL, "accept"),
    # `spawn` is always acquirable in a provide method
    "spawn_bind_in_method": (EXT_HEAD, """\
      let w2 = effect spawn Worker with { } undo w2.dispose()
      return 0
""", EXT_TAIL, "accept"),
    # the item-397 lift: a result-declared host verb on a host local
    "host_result_bind_in_method": ("""\
service W { emission fn put(k: Str) -> Bool }
component C provides w: W {
  let store = effect Map.new() undo store.drop()
  provide w { fn put(k) {
""", """\
      let ok = effect store.insert_if_absent(k, "1") undo store.remove(k)
      return ok
""", """\
  } }
}
""", "accept"),
    # the same `acquire` extern bound in the ACTIVATION body is legal
    "acquire_bind_in_activation": ("""\
type H = { fd: Int }
extern pure fn close_h(h: H) -> Unit = @py {
    return
}
extern acquire fn open_h(k: Str) -> H undo close_h(result) = @py {
    return {"fd": 1}
}
service W { emission fn put(k: Str) -> Int }
component C provides w: W {
  let h = effect open_h("x") undo close_h(h)
  provide w { fn put(k) {
""", """\
      return h.fd
""", """\
  } }
}
""", "accept"),
}


def _checker(source: str, name: str) -> str:
    from revl.compiler import compile_source
    from revl.diagnostics import classify
    from revl.errors import RevlError

    try:
        compile_source(source, name)
        return "accept"
    except RevlError as e:
        return classify(e).get("code") or "REVL"


@pytest.fixture(scope="module")
def harness():
    return load_by_path("formal_diff_corpus_block_scope_3838",
                        ROOT / "formal" / "harness" / "diff_corpus.py")


@pytest.fixture(scope="module")
def rows(harness):
    with redirect_stdout(io.StringIO()):
        out, _facts, _census = harness.export()
    return out


@pytest.fixture(scope="module")
def verdicts(harness, rows):
    return harness.reference_from_tsv(rows)


@pytest.fixture(scope="module")
def shapes(harness, tmp_path_factory):
    """`SHAPES` exported as a corpus of its own, decided on both sides."""
    root = tmp_path_factory.mktemp("block_scope_3838")
    corpus = root / "corpus"
    corpus.mkdir()
    for name, (head, body, tail, _verdict) in SHAPES.items():
        (corpus / f"{name}.rvl").write_text(head + body + tail,
                                            encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(harness, "REPO", root)
        mp.setattr(harness, "CORPUS_DIRS", ("corpus",))
        with redirect_stdout(io.StringIO()):
            out, _facts, _census = harness.export()
    ref = harness.reference_from_tsv(out)
    formal = None
    if shutil.which("lake") is not None:
        tsv_path = root / "corpus.tsv"
        tsv_path.write_text("\n".join(out) + "\n", encoding="utf-8")
        formal = harness.parse_verdicts(
            harness.run_oracle(tsv_path, root / "formal_verdicts.tsv"))
    return [r.split("\t") for r in out], ref, formal, root


def _rows(tsv, kind, rel=None):
    """The rows of `kind` (optionally for one file), each split on tabs."""
    out = []
    for line in tsv:
        parts = line.split("\t")
        if parts[0] == kind and (rel is None or parts[1] == rel):
            out.append(parts)
    return out


# ------------------------------------------------------------- the premise

@pytest.mark.parametrize("name", sorted(SHAPES))
def test_the_checker_verdict_on_each_shape(name):
    head, body, tail, verdict = SHAPES[name]
    assert _checker(head + body + tail, f"{name}.rvl") == verdict


def test_the_checker_refuses_both_fixtures(harness):
    assert harness.checker_code(G1_FIXTURE) == ("G1", "requirement")
    code, category = harness.checker_code(G4_FIXTURE)
    assert (code, category) == ("G4", "acquire")
    assert harness.ACQUIRE_POSITION_MESSAGE in harness.checker_message(G4_FIXTURE)


# -------------------------------------------------------------- the facts

def test_the_fixture_stream_closes_the_arm_before_the_read(rows):
    """The `GEV` stream of the fixture's method: the arm opens, binds `r`,
    closes, and only then is `r` read, so the fold sees it out of view."""
    events = [(r[5], r[6]) for r in _rows(rows, "GEV", G1_FIXTURE)
              if r[2] == "C" and r[3] == "w.put"]
    kinds = [k for k, _n in events]
    assert kinds.count("enter") == kinds.count("leave") >= 1
    enter_at = kinds.index("enter")
    bind_at = next(i for i, ev in enumerate(events) if ev == ("bind", "r"))
    leave_at = kinds.index("leave", bind_at)
    use_at = next(i for i, ev in enumerate(events) if ev == ("use", "r"))
    assert enter_at < bind_at < leave_at < use_at
    assert events[bind_at] == ("bind", "r")
    assert events[use_at] == ("use", "r")


def test_the_stream_covers_exactly_the_roots_the_summary_lists(rows):
    """Exporter consistency: every scope's `GAU` roots are exactly the roots
    its `GEV` stream reads, so the fold never judges a root it cannot see."""
    import collections
    gau: dict[tuple[str, str, str], set[str]] = collections.defaultdict(set)
    gev: dict[tuple[str, str, str], set[str]] = collections.defaultdict(set)
    for line in rows:
        r = line.split("\t")
        if r[0] == "GAU" and len(r) == 6:
            gau[(r[1], r[2], r[3])].add(r[4])
        elif r[0] == "GEV" and len(r) == 7 and r[5] == "use":
            gev[(r[1], r[2], r[3])].add(r[6])
    assert gau, "no GAU rows at all"
    for key, roots in gau.items():
        assert gev.get(key, set()) == roots, key


def test_the_acquire_position_facts_carry_the_head_class(rows):
    sites = [(r[5], r[6]) for r in _rows(rows, "GAP", G4_FIXTURE)]
    assert sites == [("open_h", "other")]
    assert [(r[5], r[6]) for r in _rows(rows, "GAP", OK_WITNESSED)] == \
        [("put_w", "witnessed")]
    host = [(r[5], r[6]) for r in _rows(rows, "GAP", OK_HOST_RESULT)]
    assert host == [("store", "host-result"), ("store", "host-result")]


def test_the_acquire_position_verdicts(rows, verdicts):
    assert verdicts.acquire_pos[G4_FIXTURE] == "fail"
    assert verdicts.acquire_pos[OK_WITNESSED] == "ok"
    assert verdicts.acquire_pos[OK_HOST_RESULT] == "ok"
    assert G1_FIXTURE not in verdicts.acquire_pos or \
        verdicts.acquire_pos[G1_FIXTURE] == "ok"


# ------------------------------------------- the reference vs the checker

def test_the_reference_agrees_with_the_checker_on_every_shape(shapes):
    """The G1 access fold agrees with the checker on every shape. A G4
    acquire-position refusal is invisible to that fold by design (that
    invisibility is what filed the fixture under `missed-G4`), so those
    shapes stay ok here and `acquire_pos` carries the fail."""
    _tsv, ref, _formal, root = shapes
    for name, (_h, _b, _t, verdict) in SHAPES.items():
        rel = f"corpus/{name}.rvl"
        mine = [x for k, x in ref.access.items() if k[0] == rel]
        assert mine, name
        if verdict == "accept":
            assert all(x == "ok" for x in mine), (name, mine)
        elif verdict == "G1":
            assert any(x == "fail" for x in mine), (name, mine)
        else:
            assert all(x == "ok" for x in mine), (name, mine)
            assert ref.acquire_pos.get(rel) == "fail", name


def test_the_reference_agrees_on_the_acquire_shapes(shapes):
    _tsv, ref, _formal, _root = shapes
    for name, (_h, _b, _t, verdict) in SHAPES.items():
        rel = f"corpus/{name}.rvl"
        if name not in ("acquire_bind_in_method", "witnessed_bind_in_method",
                        "spawn_bind_in_method", "host_result_bind_in_method",
                        "acquire_bind_in_activation"):
            continue
        got = ref.acquire_pos.get(rel)
        if name == "acquire_bind_in_method":
            assert got == "fail", (name, got)
        elif name == "acquire_bind_in_activation":
            assert got is None, (name, got)  # no site in a provide method
        else:
            assert got == "ok", (name, got)


# ------------------------------------------------- the fixtures file agree

def test_the_fixtures_file_under_agree(harness, verdicts, rows, tmp_path):
    (tmp_path / "harness" / "out").mkdir(parents=True)
    rels = [G1_FIXTURE, G4_FIXTURE]
    with pytest.MonkeyPatch.context() as mp, redirect_stdout(io.StringIO()):
        mp.setattr(harness, "FORMAL", tmp_path)
        fatal = harness.checker_alignment({rel: {} for rel in rels}, [],
                                          verdicts, rows)
        samples = dict(harness._ALIGN_SAMPLES)
    assert fatal == []
    assert G1_FIXTURE in samples.get("agree-G1", [])
    assert G4_FIXTURE in samples.get("agree-G4", [])


def test_the_fixture_classifies_the_read_root_undeclared(verdicts):
    key = (G1_FIXTURE, "C", "w.put", "r")
    assert verdicts.g1class[key] == "undeclared"
    assert verdicts.g1scope[(G1_FIXTURE, "C", "w.put")] == "fail"
    assert verdicts.access[(G1_FIXTURE, "C")] == "fail"


# --------------------------------------------------------- the arms bite

def test_a_blind_access_row_files_the_fixture_under_missed_g1(
        harness, verdicts, rows, tmp_path):
    """Unblinded the fixture files under agree-G1; blind the access fold and
    the same refusal files under missed-G1, so the arm demonstrably bites."""
    (tmp_path / "harness" / "out").mkdir(parents=True)
    with pytest.MonkeyPatch.context() as mp, redirect_stdout(io.StringIO()):
        mp.setattr(harness, "FORMAL", tmp_path)
        clean = harness.checker_alignment({G1_FIXTURE: {}}, [], verdicts, rows)
        blind = verdicts._replace(
            access={k: "ok" for k in verdicts.access},
            g1scope={k: "ok" for k in verdicts.g1scope})
        fatal = harness.checker_alignment({G1_FIXTURE: {}}, [], blind, rows)
    assert clean == []
    assert fatal == [f"missed-G1: {G1_FIXTURE}"]


def test_a_blind_acquire_row_files_the_fixture_under_missed_g4(
        harness, verdicts, rows, tmp_path):
    """Unblinded the fixture files under agree-G4; blind the acquire-position
    fold and the same refusal files under missed-G4."""
    (tmp_path / "harness" / "out").mkdir(parents=True)
    with pytest.MonkeyPatch.context() as mp, redirect_stdout(io.StringIO()):
        mp.setattr(harness, "FORMAL", tmp_path)
        clean = harness.checker_alignment({G4_FIXTURE: {}}, [], verdicts, rows)
        blind = verdicts._replace(
            acquire_pos={k: "ok" for k in verdicts.acquire_pos})
        fatal = harness.checker_alignment({G4_FIXTURE: {}}, [], blind, rows)
    assert clean == []
    assert fatal == [f"missed-G4: {G4_FIXTURE}"]


def test_the_acquire_coverage_ratchet_bites_without_the_refused_site(
        harness, rows):
    with redirect_stdout(io.StringIO()):
        harness.export()
    harness.reference_from_tsv(rows)
    assert harness.acquire_position_coverage() == []
    stripped = [r for r in rows
                if not (r.startswith("GAP\t") and r.split("\t")[1] == G4_FIXTURE)]
    harness.reference_from_tsv(stripped)
    findings = harness.acquire_position_coverage()
    harness.reference_from_tsv(rows)
    assert any("other" in f for f in findings), findings


# ------------------------------------------------- the Lean oracle agrees

def test_the_lean_oracle_agrees_on_the_shapes(shapes):
    _tsv, ref, formal, _root = shapes
    if formal is None:
        pytest.skip("lake is not on PATH; the formal gate runs this half")
    assert formal.access == ref.access
    assert formal.g1scope == ref.g1scope
    assert formal.g1class == ref.g1class
    assert formal.acquire_pos == ref.acquire_pos


def test_the_lean_oracle_agrees_on_the_whole_corpus(harness, rows, verdicts,
                                                    tmp_path_factory):
    if shutil.which("lake") is None:
        pytest.skip("lake is not on PATH; the formal gate runs this half")
    root = tmp_path_factory.mktemp("block_scope_oracle")
    tsv = root / "corpus.tsv"
    tsv.write_text("\n".join(rows) + "\n", encoding="utf-8")
    formal = harness.parse_verdicts(
        harness.run_oracle(tsv, root / "formal_verdicts.tsv"))
    assert formal.access == verdicts.access
    assert formal.g1scope == verdicts.g1scope
    assert formal.g1class == verdicts.g1class
    assert formal.acquire_pos == verdicts.acquire_pos
    assert formal.g1class, "the oracle classified no root at all"

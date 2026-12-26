"""Issue #4626: the self-host gate refuses a bare `return` in a fn that
declares a return type, with the reference's tag and message.

The reference's statement loop (src/revl/lower.py) raises "bare `return` in a
function declared to return `<T>`" at the return's own line, code-less; the
design's §4.3 vocabulary (docs/design/457-selfhost-type-layer.md) files the
message under the append-only TYPE tag, and selfhost/lower.rvl's fb_walk
return arm now spells it byte for byte. This file pins the agreement
directly — gate wire against the reference's live RevlError — rather than
adding rows to tests/test_selfhost_lower.py's REJECTED_PROGRAMS /
ACCEPTED_PROGRAMS: those lists are census-enumerated oracle corpora whose
provenance floor (tests/fixtures/corpus_provenance.json, selfhost_oracle 82%)
has no headroom for new loop-authored programs, so the parity cases live here.

The block-arm document is the regression guard for the marker itself: fb_one
used to mark a return `bare` both when genuinely bare and when its written
expression the token reader cannot parse (a match with block arms), which a
first version of this fix falsely refused; the marker now comes from the
token following the keyword, and written-but-unparsed returns keep stepping
over.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from test_selfhost_compile import _exec_selfhost  # noqa: E402
from test_selfhost_lower import _classify  # noqa: E402


@pytest.fixture(scope="module")
def driver():
    return _exec_selfhost("selfhost/compile.rvl")


@pytest.fixture(scope="module")
def gate():
    return _exec_selfhost("selfhost/lower.rvl")


def _ref(src: str, name: str):
    """("", "") when the reference admits, else (line, message)."""
    try:
        compile_source(src, f"{name}.rvl")
        return None
    except RevlError as e:
        return e.line, e.message


#: the issue's five reproducers plus the spelling edges. T is the erased,
#: tparam-marked return spelling the reference renders in the message.
REFUSALS = {
    "bare_typed": "fn f() -> Int { return }",
    "bare_after_let": "fn f() -> Int { let x = 1; return }",
    "bare_str": "fn f() -> Str { return }",
    "bare_list": "fn f() -> List[Int] { return }",
    "bare_in_if_arm": "fn f() -> Int { if (true) { return } return 1 }",
    "alias_erases": "type A = Int\nfn f() -> A { return }",
    "tparam_marks": "fn f(x: T) -> T { return }",
    "unit_declared": "fn f() -> Unit { return }",
    "nested_type": "fn f() -> List[Opt[Int]] { return }",
    "multiline_anchor": "fn f() -> Int {\n  let x = 1\n  return\n}",
}

#: both sides admit these; the gate must not start refusing them now that the
#: typed-fn refusal is wired.
ADMISSIONS = {
    "untyped_bare": "fn f() { return }",
    "normal_return": "fn f() -> Int { return 1 }",
    "test_body_bare": 'test "t" { return }',
    "match_block_arms": """pub type S = { name: Str, rows: List[Str] }
fn pick(r: Result[List[S], Str], name: Str) -> S {
  let missing = { name: "", rows: ["missing"] }
  return match r {
    Ok(xs) => {
      var found = missing
      for (x of xs) { if (x.name == name) { found = x } }
      found
    },
    Err(e) => { name: e, rows: [] },
  }
}
""",
}


@pytest.mark.parametrize("name", sorted(REFUSALS))
def test_bare_return_in_a_typed_fn_refuses_with_the_reference_words(
        driver, gate, name):
    src = REFUSALS[name]
    ref = _ref(src, name)
    assert ref is not None, f"corpus bug: the reference admits {name}"
    line, message = ref
    want = f"TYPE|{message}"
    got = gate["admit_src"](src)
    assert got == want, f"gate wire {got!r} != reference {want!r}"
    # the driver wraps the same verdict and never emits target code
    out = driver["compile_to_at"](src, "py", f"{name}.rvl")
    assert out == f"REFUSED|{want}", out[:120]
    # the oracle files the message under the design's TYPE family
    assert _classify(_ref_error(src, name)) == "TYPE"


def _ref_error(src: str, name: str) -> RevlError:
    try:
        compile_source(src, f"{name}.rvl")
    except RevlError as e:
        return e
    raise AssertionError(f"corpus bug: the reference admits {name}")


@pytest.mark.parametrize("name", sorted(ADMISSIONS))
def test_the_admitting_twin_shapes_stay_admitted(driver, gate, name):
    src = ADMISSIONS[name]
    assert _ref(src, name) is None, f"corpus bug: the reference refuses {name}"
    assert gate["admit_src"](src) == "", name
    out = driver["compile_to_at"](src, "py", f"{name}.rvl")
    assert not out.startswith("REFUSED"), out[:120]


def test_the_block_arm_corpus_document_stays_admitted(gate):
    """The document that caught the first version of this fix: its returns
    carry written match expressions the token reader cannot parse, and those
    must keep stepping over rather than reading as bare returns."""
    path = ROOT / "tests" / "fixtures" / "emit_ts_corpus" / "block_arm_records.rvl"
    src = path.read_text(encoding="utf-8")
    assert _ref(src, "block_arm_records") is None
    assert gate["admit_src"](src) == ""


def test_the_refusal_anchors_at_the_return_line(gate):
    src = "fn f() -> Int {\n  let x = 1\n  return\n}"
    line, _ = _ref(src, "anchor")
    assert line == 3
    got = gate["admit_src"](src)
    assert got.startswith("TYPE|bare `return`"), got

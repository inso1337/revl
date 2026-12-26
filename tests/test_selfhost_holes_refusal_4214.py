"""Issue #4214: the self-host EMITTED a program that still has a typed hole —
`n = <<UNSUPPORTED-EXPR:hole>>`, target source no host compiler can load —
where the reference refuses.

The reference's rule (docs/holes.md, src/revl/holes.py): a draft with an open
hole COMPILES — the checker verdicts the parts an author has written — but may
never run, so `compile_to` runs `refuse_admission` on the IR before any
emitter and every backend carries the same walk as a backstop. The refusal is
the T3 diagnostic: `admission refused: this candidate still has N typed
holes — file:line (`Type`), ...`.

`selfhost/compile.rvl` now ports that walk as `holes_refusal`, called in
`compile_to_at` and `compile_to_into` after the IR is parsed and before any
emitter runs: the EMITTABLE sections only (components, functions, tests,
externs — the compiler's own `holes` report is not IR), an ITERATIVE pre-order
with children pushed reversed so they pop in order (a recursive walk met the
host stack on a deep expression, reference issue #3399), the stable sort by
line the reference applies before rendering, and the driver's document name
rendered in the message (the producer stamps `"<string>"` on every hole
node's `file` key — an environment artifact no emitter read until this walk
did). The wire is the reference's own `code|message`, the shape every
REFUSED wire carries.

Each case below asserts the native wire is BYTE-IDENTICAL to the reference's
T3 diagnostic (`"REFUSED|" + code + "|" + message`), and the filled control
asserts a hole-free document still emits.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_files, compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.holes import refuse_admission  # noqa: E402
from test_selfhost_compile import _exec_selfhost  # noqa: E402


@pytest.fixture(scope="module")
def native_driver():
    return _exec_selfhost("selfhost/compile.rvl")


def _reference_wire(src: str) -> str:
    """The reference's refusal rendered in the REFUSED wire shape, "EMIT" when
    the reference admits the draft (a hole-free document)."""
    try:
        refuse_admission(compile_source(src))
        return "EMIT"
    except RevlError as e:
        return "REFUSED|" + str(e.code) + "|" + e.message


CASES = {
    # the issue's reproducer, verbatim
    "issue_repro": '''fn cap() -> Int {
  let n: Int = hole "worker pool size"
  return n
}
''',
    # plural and the summarize census
    "two_holes": '''fn cap() -> Int {
  let n: Int = hole "worker pool size"
  let m: Int = hole "retry budget"
  return n + m
}
''',
    # more than three holes: ", and N more"
    "five_holes": '''fn cap() -> Int {
  let a: Int = hole "a"
  let b: Int = hole "b"
  let c: Int = hole "c"
  let d: Int = hole "d"
  let e: Int = hole "e"
  return a + b + c + d + e
}
''',
    # the type stated outright
    "explicit_type": '''fn name() -> Str {
  let n: Str = hole[Str] "the operator name"
  return n
}
''',
    # no message, type pinned from the return position
    "bare_hole_return": '''fn name() -> Str {
  return hole
}
''',
    "return_position": '''fn budget() -> Int {
  return hole "the retry budget"
}
''',
    # the tests section is an emittable section too
    "hole_in_test": '''fn one() -> Int { return 1 }
test "t" {
  let n: Int = hole "test obligation"
  assert one() == n
}
''',
    # the type stated through an alias, which the reference erases before
    # rendering (issue #2514): the message says `Int` on both sides
    "hole_alias": '''type M = Int
fn helper(x: Int) -> Int { return hole[M] "a function body" }
''',
    # the filled twin: no hole, both trees emit
    "filled_control": '''fn cap() -> Int {
  let n: Int = 4
  return n
}
''',
}


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.parametrize("tier", ("py", "ts"))
def test_hole_draft_is_refused_like_the_reference(native_driver, name, tier):
    src = CASES[name]
    want = _reference_wire(src)
    got = native_driver["compile_to"](src, tier)
    if want == "EMIT":
        # the filled control: no refusal, and no unsupported marker either
        assert not got.startswith("REFUSED|"), got[:120]
        assert "<<UNSUPPORTED" not in got, got[:120]
        return
    # non-vacuity: the reference really refuses with T3
    assert want.startswith("REFUSED|T3|"), want[:120]
    assert got == want, got[:200]


def test_compile_to_at_renders_the_document_name(native_driver, tmp_path):
    """The issue's exact call form: `compile_to_at(source, "py", path)`. The
    message names the document the way the reference stamps it — the
    CWD-relative spelling — not the producer's hardcoded `"<string>"`."""
    src = CASES["issue_repro"]
    doc = tmp_path / "draft.rvl"
    doc.write_text(src, encoding="utf-8")
    with pytest.raises(RevlError) as refused:
        refuse_admission(compile_files([str(doc)]))
    want = "REFUSED|" + str(refused.value.code) + "|" + refused.value.message
    got = native_driver["compile_to_at"](src, "py", str(doc))
    assert got == want, got[:200]


def test_compile_to_into_refuses_too(native_driver):
    """The manifest-aware driver carries the same guard."""
    src = CASES["issue_repro"]
    want = _reference_wire(src)
    got = native_driver["compile_to_into"](src, "py", "")
    assert got == want, got[:200]


def test_the_walk_is_iterative_on_a_deep_ir(native_driver):
    """Reference issue #3399 is why the walk is iterative: a recursive walk met
    the host stack on a deep expression. A 5000-deep IR must be walked without
    a RecursionError and the hole at the bottom found."""
    hole = {"kind": "hole", "type": "Int", "file": "<string>", "line": 2,
            "message": "deep"}
    node = hole
    for _ in range(5000):
        node = {"kind": "bin", "left": node, "right": {"kind": "lit", "value": 1}}
    ir = {"functions": [{"name": "deep",
                         "body": [{"step": "let", "value": node}]}]}
    parsed = native_driver["json_parse"](json.dumps(ir))
    got = native_driver["holes_refusal"](parsed, "<string>")
    assert got == ("T3|admission refused: this candidate still has 1 typed "
                   "hole — <string>:2 (`Int`)"), got[:200]

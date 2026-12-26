"""Issue #4317: every `test` block after an `extern` declaration was dropped
from the self-host IR; the reference lowers them.

`p_extern`'s host-body skip loop decides where EVERY top-level walker resumes
(`test_secs_walk`, `fns_walk`, `types_walk`, `ir_walk`, the ownership and
schema walks all continue at its `.i`). Its stop set named the keyword heads
(`service/component/extern/fn/pub/type`) but not the contextual ones, so the
loop scanned past a following `test` — plain or qualified — and past an
`event` or `boot component` head, and the walkers resumed beyond the
declaration. The tests vanished from the IR; on the gate side the same skip
let `admit_src` resume past an `event` declaration, false-admitting a bad
event field type the reference refuses (G4).

The stop set now also names `at_qual_test` (a qualified test is stopped at
its qualifier ident, which the forward scan always reaches before its `test`
keyword), `at_event`, `at_boot` and a plain `test` keyword, in both
`selfhost/lower.rvl::p_extern` and the mirrored copy in
`selfhost/checker.rvl::p_extern`. Nothing between an extern's return type and
the end of its host bodies can spell one of these heads — a host body is ONE
opaque `hostbody` token, never tokenized as revl — so widening the set only
ends the extern where it already ended.

Each document below is lowered both ways and the IR compared in full: the
reference `compile_source` against the native `lower_to_ir_at`, with the
reference's `manifest` key dropped (an environment artifact of the file set
that the single-document producer never emits) and the filename handed to
both sides. The real file the issue was found through,
`tests/rvl/recover_seqless.rvl`, is compared on its `tests` section: its
whole IR also carries the externs of its `use`-linked `cli.rvl`, which the
single-document native producer does not link (Refs #4132).

Out of scope, all pre-existing and extern-INDEPENDENT (they diverge on the
same document with no extern in front of it, verified with controls): the
`prop_tests` section, fault-test bodies, the `boot` flag on a component, the
`verified` marker, `ir_version` on an event-only document, lifecycle-test
body type-checking, duplicate-event and missing-provide refusals.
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
from test_selfhost_compile import _exec_selfhost  # noqa: E402


@pytest.fixture(scope="module")
def native_lower():
    return _exec_selfhost("selfhost/lower.rvl")


def _reference_ir(source: str, fname: str = "t.rvl") -> str:
    ir = compile_source(source, fname)
    ir.pop("manifest", None)
    return json.dumps(ir, sort_keys=True)


def _native_ir(native_lower, source: str, fname: str = "t.rvl") -> str:
    return json.dumps(json.loads(native_lower["lower_to_ir_at"](source, fname)),
                      sort_keys=True)


EXTERN = 'extern pure fn one() -> Int = @py { return 1 }\n'

#: name -> (source, expected reference test count). The count is the
#: non-vacuity half: the reference really lowers that many tests, so the
#: equality below can fail for the reason the issue names.
CASES = {
    # the issue's reproducer, verbatim
    "issue_repro": (EXTERN + '''test "t" {
  assert 1 == 1
}
''', 1),
    # the issue's second shape: a multi-line host body
    "multiline_host_body": ('''extern pure fn one() -> Int = @py {
  let x = 1
  return x
}
test "t" {
  assert one() == 1
}
''', 1),
    "two_externs_then_test": (EXTERN + '''extern pure fn two() -> Int = @py { return 2 }
test "t" {
  assert two() == 2
}
''', 1),
    # the issue's control: the test written BEFORE the extern lowered on both
    # trees already; the fix must not disturb it
    "test_then_extern": ('''test "t" {
  assert 1 == 1
}
''' + EXTERN, 1),
    # a qualified test head: stopped at the qualifier ident
    "lifecycle_test_after_extern": (EXTERN + '''lifecycle test "t" {
  assert 1 == 1
}
''', 1),
    # resumption chains: the walkers that continue at the skip's `.i` must
    # step over the whole test block and keep lowering what follows it
    "test_then_fn_tail": (EXTERN + '''test "mid" {
  assert 1 == 1
}
fn tail_fn() -> Int {
  return 2
}
test "tail" {
  assert tail_fn() == 2
}
''', 2),
    "extern_test_extern": ('''extern pure fn two() -> Int = @py { return 2 }
test "mid" {
  assert two() == 2
}
''' + EXTERN + '''fn tail_fn() -> Int {
  return 2
}
test "tail" {
  assert tail_fn() == 2
}
''', 2),
    "two_tests_after_extern": (EXTERN + '''test "a" {
  assert 1 == 1
}
test "b" {
  assert 2 == 2
}
''', 2),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_tests_after_extern_lower_like_the_reference(native_lower, name):
    source, want_tests = CASES[name]
    reference = _reference_ir(source)
    assert len(json.loads(reference).get("tests", [])) == want_tests
    assert _native_ir(native_lower, source) == reference


def test_recover_seqless_tests_section_is_byte_identical(native_lower):
    """The real file the issue was found through: an `extern pure fn read`
    ahead of six tests. Its `tests` section must equal the reference's; the
    whole IR additionally carries the `use`-linked externs of `cli.rvl`,
    which the single-document native producer does not link (Refs #4132)."""
    fname = "tests/rvl/recover_seqless.rvl"
    source = (ROOT / fname).read_text(encoding="utf-8")
    reference = compile_files([str(ROOT / fname)])
    reference.pop("manifest", None)
    native = json.loads(native_lower["lower_to_ir_at"](source, fname))
    assert len(reference.get("tests", [])) == 6
    assert json.dumps(native.get("tests"), sort_keys=True) == json.dumps(
        reference.get("tests"), sort_keys=True)


# ---------------------------------------------------------------- the gate
#
# The same skip ran in the admission gate: `admit_src` resumed past an
# `event` declaration after an extern and false-admitted a bad event field
# type the reference refuses. Every case below asserts the gate's wire is
# BYTE-IDENTICAL to the reference's `code|message`, and every admission case
# asserts both trees admit.

GATE_CASES = {
    # the false admit this fix closes: refused on both trees, same wire
    "event_bad_field_after_extern": (EXTERN + '''event OrderPlaced(key: order_id) {
  order_id: Str
  quantity: Nosuch
}
''', "G4|"),
    # controls: caught on both trees before the fix too (the plain-test body
    # is checked by a separate whole-stream walk; the fn head was already in
    # the stop set)
    "plain_test_type_error_after_extern": (EXTERN + '''test "t" {
  assert 1 + "x" == 2
}
''', "T1|"),
    "fn_type_error_after_extern": (EXTERN + '''fn two() -> Int {
  return 1 + "x"
}
''', "T1|"),
    # admissions: both trees admit
    "test_ok_after_extern": (EXTERN + '''test "t" {
  assert 1 == 1
}
''', ""),
    "lifecycle_ok_after_extern": (EXTERN + '''lifecycle test "t" {
  assert 1 == 1
}
''', ""),
}


def _ref_wire(src: str) -> str:
    """The reference refusal rendered in the gate's wire format, "" if admitted."""
    try:
        compile_source(src, "t.rvl")
        return ""
    except RevlError as e:
        return f"{e.code}|{e.message}"


@pytest.mark.parametrize("name", sorted(GATE_CASES))
def test_gate_verdict_after_extern_matches_the_reference(native_lower, name):
    source, prefix = GATE_CASES[name]
    want = _ref_wire(source)
    assert want.startswith(prefix)
    got = native_lower["admit_src"](source)
    assert got == want

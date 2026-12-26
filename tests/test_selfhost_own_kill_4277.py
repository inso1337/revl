"""Issue #4277: an occurrence inside an unmodelled statement (an `assert`, an
expression statement, a destructure) kills the names it mentions, so a write
after it carries no `unique` marker — exactly as the reference stamps.

The reference's ownership walk (`src/revl/ownership.py`) falls back to
`_kill_subtree` for every step shape it does not model: it forgets every name
reachable from the step, bound or read, blind to the retention summary, and a
write whose name was forgotten takes no marker (`_apply` pops `unique` for a
None level). The self-host scanned such a step as "other" but gensed its value
WITH the retention summary, so a name read in a non-retaining position — the
`seen` of `assert !has(seen, p)`, where `has` keeps nothing — stayed owned,
and the reassignment after the assert was stamped `unique: true` where the
reference stamps nothing. On the py tier that marker is the difference between
the destructive `seen.append(p)` and the persistent form, so the divergence was
not cosmetic.

`selfhost/lower.rvl` now ports `_kill_subtree` (`own_kill`): the "other"
branch forgets every name the step mentions, including field names, record
field names, destructuring binds, arrow parameters and match-arm payloads.

Each document below is lowered both ways and the IR compared in full: the
reference `compile_source` against the native `lower_to_ir_at`, with the
reference's `manifest` key dropped (an environment artifact of the file set
that the single-document producer never emits; these documents declare no
components) and the filename handed to both sides. The real file the issue was
found through, `selfhost/kernel_boundary.rvl`, is compared whole.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402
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


HAS = 'fn has(xs: List[Str], s: Str) -> Bool { return xs.length() > 0 && s == s }\n'

#: name -> (source, needle). The needle must appear in the REFERENCE ir, so the
#: equality below can fail for the reason the issue names; None marks a parity
#: control that already agreed before the fix.
CASES = {
    # the issue's reproducer: the assert occurrence must leave the
    # reassignment unmarked
    "issue_repro": (HAS + '''test "t" {
  var seen: List[Str] = []
  for (p of ["a", "b"]) {
    assert !has(seen, p)
    seen = seen.push(p)
  }
  assert seen.length() == 2
}
''', None),
    # the issue's control: a `let` binding of the same call DOES consume, and
    # both compilers stamp the reassignment — the fix must not over-kill
    "let_variant": (HAS + '''test "t" {
  var seen: List[Str] = []
  for (p of ["a", "b"]) {
    let b = !has(seen, p)
    seen = seen.push(p)
  }
  assert seen.length() == 2
}
''', '"unique": true'),
    # an expression statement is an unmodelled step too
    "expr_statement": ('''fn g(xs: List[Str]) -> Int { return xs.length() }
fn f() -> Int {
  var seen: List[Str] = []
  g(seen)
  seen = seen.push("a")
  return seen.length()
}
''', None),
    # the kill walk's traversal shapes, each inside an assert
    "assert_field_name": ('''type P = { a: Int }
fn f(p: P) -> Int {
  var a: Int = 5
  assert p.a == 1
  a = a + 1
  return a
}
''', None),
    "assert_record_literal": ('''fn f() -> Int {
  var a: Int = 5
  assert { a: 1 }.a == 1
  a = a + 1
  return a
}
''', None),
    "assert_match": ('''fn f(o: Opt[Int]) -> Int {
  var v: Int = 5
  assert match o { Some(x) => x == 1, None => false }
  v = v + 1
  return v
}
''', None),
    "assert_index": ('''fn f(xs: List[Int]) -> Int {
  var i: Int = 0
  assert xs[i] == 1
  i = i + 1
  return i
}
''', None),
    "assert_optcall": ('''fn f(o: Opt[List[Int]]) -> Int {
  var n: Int = 5
  assert o?.length() == 1
  n = n + 1
  return n
}
''', None),
    "assert_template": ('''fn f(s: Str) -> Int {
  var n: Int = 5
  assert `${s}` == `x`
  n = n + 1
  return n
}
''', None),
    # destructures carry the names they bind, which the kill pops too
    "destructure_record": ('''type R = { a: Int, b: Int }
fn f(r: R) -> Int {
  var x: Int = 1
  let { a, b } = r
  x = x + a
  return x + b
}
''', None),
    "destructure_list": ('''fn f(xs: List[Int]) -> Int {
  var head: Int = 0
  var [h, ...rest] = xs
  head = head + h
  return head
}
''', None),
    # parity controls: no unmodelled step, marks unchanged by the fix
    "loop_accumulator": ('''fn f(xs: List[Int]) -> Int {
  var out: List[Int] = []
  for (x of xs) {
    if (x > 0) { out = out.push(x) }
  }
  return out.length()
}
''', '"unique": true'),
    "plain_arithmetic": ('fn f(a: Int, b: Int) -> Int { return a + b }\n', None),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_unmodelled_step_kills_like_the_reference(native_lower, name):
    source, needle = CASES[name]
    reference = _reference_ir(source)
    if needle is not None:
        # non-vacuity in both directions: the reference really carries (or
        # really lacks) the mark this case is about
        assert needle in reference
    if name == "issue_repro" or name == "expr_statement":
        # the reassignment after the unmodelled step carries no marker on
        # either side
        assert '"unique"' not in reference
    assert _native_ir(native_lower, source) == reference


def test_kernel_boundary_ir_is_byte_identical(native_lower):
    """The real file the issue was found through: its whole IR — every test
    body, every assert occurrence — must equal the reference's."""
    fname = "selfhost/kernel_boundary.rvl"
    source = (ROOT / fname).read_text(encoding="utf-8")
    assert _native_ir(native_lower, source, fname) == _reference_ir(source, fname)


TIER_SUBDIR = {"py": "python", "ts": "typescript"}


def _load_reference_emit(tier: str):
    spec = importlib.util.spec_from_file_location(
        "ref_emit_" + tier + "_4277", ROOT / "backends" / TIER_SUBDIR[tier] / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.emit


@pytest.fixture(scope="module")
def native_driver():
    ns = _exec_selfhost("selfhost/compile.rvl")
    # the reference's parse_file stamps a file's CWD-relative spelling, and an
    # assert step's `file` key reaches the emitted bytes, so the path-taking
    # driver is handed the same spelling
    native_at = ns["compile_to_at"]
    ns["compile_to_at"] = lambda s, t, p: native_at(s, t, os.path.relpath(p) if p else p)
    return ns


@pytest.fixture(scope="module")
def reference_emit():
    return {tier: _load_reference_emit(tier) for tier in TIER_SUBDIR}


@pytest.mark.parametrize("tier", ("py", "ts"))
def test_emitted_bytes_match_after_an_assert(native_driver, reference_emit, tier):
    """End to end: the marker decides the emitted write — `unique` renders the
    destructive in-place append on py, its absence the persistent form — so the
    bytes after an assert occurrence must equal the reference's."""
    source = CASES["issue_repro"][0]
    want = reference_emit[tier](compile_source(source, "t.rvl"))
    got = native_driver["compile_to_at"](source, tier, "t.rvl")
    assert got == want
    # non-vacuity: the let variant really does emit the in-place form on py,
    # so the comparison above discriminates
    if tier == "py":
        let_src = CASES["let_variant"][0]
        assert "append" in reference_emit[tier](compile_source(let_src, "t.rvl"))

"""Issue #4468, finding P4-TAINT-004 (HIGH): `let` bindings inside a
provide-method match block arm never reached the arm's tail.

A provide-method match block arm lowers inline as `{kind: "do", stmts: [...],
tail: ...}` (lower.py's block-arm lowering; module-fn arms are lambda-lifted
instead and walked as calls). `taint_of` had no `do` arm, so the node fell to
the union fallback, which evaluates the let VALUES but never binds the names:
the tail read every block-local as CLEAN, and a secret bound in the arm
reached a sink unchecked while the same arm in a module fn is refused.

`taint_of` now has a `do` arm that walks the statements through `_stmt` (the
let arm binds into env; the lowered names are unique safe names, so the
bindings cannot collide with an outer scope) and then evaluates the tail in
that env.

These tests pin the definition of done:

  * a secret bound in a provide-method block arm and passed to a Trusted sink
    in the tail is REFUSED with G-SECRET-FLOW — whether the match result is
    returned or bound to an unused let (the shape that compiled clean on
    main);
  * the same arm in a module fn is refused identically (control — refused on
    base too);
  * a clean block arm still compiles, with the binding readable in the tail.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402

HEADER = (
    'extern pure fn mint(u: Str) -> Secret[Str] = @py { return "tok-" + u }\n'
    'extern pure fn run(cmd: Trusted[Str]) -> Int = @py { return 0 }\n'
)


def _provide(body: str) -> str:
    return (HEADER
            + 'service Ops { fn ping(o: Opt[Str]) -> Int }\n'
            + 'component Biller provides ops: Ops {\n'
            + '  provide ops {\n'
            + '    fn ping(o) -> Int {\n'
            + body
            + '    }\n'
            + '  }\n'
            + '}\n')


#: the shape that compiled clean on main: the match result is bound to an
#: unused let, so the arm's union taint never reaches a checked position
#: while the sink call inside the arm read the binding as CLEAN
LET_BOUND_SECRET_ARM = _provide(
    '      let z = match o {\n'
    '        Some(v) => { let y = mint(v); run(y) },\n'
    '        None => 0\n'
    '      }\n'
    '      return 1\n')

#: the same arm with the match returned directly
RETURNED_SECRET_ARM = _provide(
    '      return match o {\n'
    '        Some(v) => { let y = mint(v); run(y) },\n'
    '        None => 0\n'
    '      }\n')

#: the same arm in a module fn (lambda-lifted and walked — refused on base too)
MODULE_FN_CONTROL = (HEADER
                     + 'fn leak(o: Opt[Str]) -> Int {\n'
                     + '  let z = match o {\n'
                     + '    Some(v) => { let y = mint(v); run(y) },\n'
                     + '    None => 0\n'
                     + '  }\n'
                     + '  return 1\n'
                     + '}\n')

#: a clean binding read in the tail — must keep compiling
CLEAN_ARM = _provide(
    '      let z = match o {\n'
    '        Some(v) => { let y = v; run(y) },\n'
    '        None => 0\n'
    '      }\n'
    '      return z\n')


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "blockarm.rvl")
    return excinfo.value


def test_secret_bound_in_block_arm_reaching_sink_is_refused():
    err = _refusal(LET_BOUND_SECRET_ARM)
    assert err.code == "G-SECRET-FLOW"
    assert "run" in err.message


def test_returned_match_with_secret_arm_is_refused_at_the_sink():
    err = _refusal(RETURNED_SECRET_ARM)
    assert err.code == "G-SECRET-FLOW"
    assert "run" in err.message


def test_module_fn_control_is_refused_the_same_way():
    err = _refusal(MODULE_FN_CONTROL)
    assert err.code == "G-SECRET-FLOW"
    assert "run" in err.message


def test_clean_block_arm_still_compiles():
    compile_source(CLEAN_ARM, "blockarm.rvl")

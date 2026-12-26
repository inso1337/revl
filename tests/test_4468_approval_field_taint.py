"""Issue #4468, finding P4-TAINT-003 (HIGH): calls inside
`await approval[C] { field: <expr> }` skipped every taint check.

The approval step lowers its fields as `[name, expr]` pairs
(`lower._lower_let_approval`). The statement walker's generic fallback sends
lists to `_stmt`, which iterates children but never evaluates an expression
node itself — so a call in a field position was never checked: the issue's
reproducer `let a = await approval[log] { evidence: logit(config.api_key) }`
flowed a confidential value into a Trusted sink and compiled exit 0, while
the same call as an ordinary statement is refused.

`_stmt` now has an explicit `approval` arm that evaluates each field
expression through `taint_of` — the same value-position evaluation the
`return`/`emit`/`expr`/`fail` arms use — so field calls get the ordinary
sink and origin checks.

These tests pin the definition of done:

  * a Secret[T] reaching a disclosure sink through an approval field is
    REFUSED with G-SECRET-FLOW (the issue's reproducer shape), in single-
    and multi-field blocks;
  * the same call as an ordinary statement is refused identically (control);
  * benign field expressions — a clean call, a literal, an arithmetic
    expression — still compile, and ordinary approval blocks are unchanged.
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
    'extern emission[log] fn logit(m: Str) -> Int = @py { return 0 }\n'
    'extern emission fn charge(sink: Str, msg: Str) requires approval = @py { return }\n'
    'service Ops { fn ping() -> Int }\n'
)


def _component(body: str) -> str:
    return (HEADER
            + 'component Biller provides ops: Ops {\n'
            + body
            + '  emit charge("s", "m") with a\n'
            + '  provide ops { fn ping() = 1 }\n'
            + '}\n')


#: the issue's reproducer shape: a secret minted inside a field expression and
#: passed straight to a disclosure sink
SECRET_IN_FIELD = _component(
    '  let a = await approval["charge"] { evidence: logit(mint("x")) }\n')

#: the same flow with a plain field in front of the offending one
SECRET_IN_SECOND_FIELD = _component(
    '  let a = await approval["charge"] { note: "ok", evidence: logit(mint("x")) }\n')

#: the same call as an ordinary statement (the control — refused on base too)
ORDINARY_CONTROL = (HEADER
                    + 'fn leak() -> Int { return logit(mint("x")) }\n')

#: field expressions that must keep compiling
BENIGN_FIELDS = _component(
    '  let a = await approval["charge"] { evidence: logit("plain"), note: 1 + 2 }\n')

#: an ordinary approval block with no calls in its fields
PLAIN_APPROVAL = _component(
    '  let a = await approval["charge"] { amount: 1 }\n')


def _refusal(src: str) -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "approval.rvl")
    return excinfo.value


def test_secret_call_in_approval_field_is_refused():
    err = _refusal(SECRET_IN_FIELD)
    assert err.code == "G-SECRET-FLOW"
    assert "logit" in err.message


def test_secret_call_in_second_field_is_refused():
    err = _refusal(SECRET_IN_SECOND_FIELD)
    assert err.code == "G-SECRET-FLOW"
    assert "logit" in err.message


def test_ordinary_statement_control_is_refused_the_same_way():
    err = _refusal(ORDINARY_CONTROL)
    assert err.code == "G-SECRET-FLOW"
    assert "logit" in err.message


def test_benign_field_expressions_still_compile():
    compile_source(BENIGN_FIELDS, "approval.rvl")


def test_plain_approval_block_still_compiles():
    compile_source(PLAIN_APPROVAL, "approval.rvl")

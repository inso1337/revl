"""Issue #4524: `admit_ambient` ran no `lex_dollar_scan`, so a plain string
carrying a complete `${...}` — refused by the reference lexer with "a plain
\"...\" string does not interpolate" — reached `parse_prog_ts` as a bare error
token and surfaced as the misleading parse-stage "unbalanced braces in fn
body". Both paths refused (no admission bypass); the diagnostic was wrong.

`admit_src` and `admit_all` run `lex_dollar_scan` immediately after `lex_src`;
`admit_ambient` now does too, ahead of the foreign redirect and every
parse-stage refusal, so the empty-manifest invariant of
`tests/test_selfhost_admit_into.py` (`admit_ambient(src, "") == admit_src(src)`
byte for byte) holds for this token as it does for the corpus already there.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402

import test_selfhost_lower as lower_oracle  # noqa: E402

DOLLAR_WIRE = (
    "BAD|a plain `\"...\"` string does not interpolate — a complete `${...}` "
    "in it is refused, not emitted literally (issue #3502)"
)

PLAIN_STRING_DOLLAR_SOURCES = [
    'fn f() -> Str { return "hi ${name}" }',
    'fn f() -> Str = "hi ${name}"',
    'component C { fn f() -> Str = "hi ${name}" }',
]


@pytest.fixture(scope="module")
def ns():
    return lower_oracle._exec_emitted()


@pytest.fixture(scope="module")
def compile_rvl():
    import test_selfhost_compile as tc

    return tc._exec_selfhost("selfhost/compile.rvl")


@pytest.mark.parametrize("source", PLAIN_STRING_DOLLAR_SOURCES)
def test_admit_ambient_speaks_the_dollar_refusal_like_admit_src(ns, source):
    assert ns["admit_src"](source) == DOLLAR_WIRE
    assert ns["admit_ambient"](source, "") == DOLLAR_WIRE


def test_the_dollar_refusal_rides_ahead_of_parse_stage_refusals(ns):
    """A lexer-stage refusal outranks a parse-stage one on BOTH entry points:
    the second line below is a parse error, and the old `admit_ambient` reported
    it instead of the dollar refusal the reference raises first."""
    source = 'fn f() -> Str = "hi ${name}"\nfn broken( {'
    assert ns["admit_src"](source) == DOLLAR_WIRE
    assert ns["admit_ambient"](source, "") == DOLLAR_WIRE


def test_the_reference_refuses_the_same_sentence():
    try:
        compile_source('fn f() -> Str = "hi ${name}"', "candidate.rvl")
    except RevlError as error:
        assert "does not interpolate" in error.message
    else:
        pytest.fail("the reference must refuse a plain-string interpolation")


def test_literal_dollar_braces_in_a_triple_quoted_string_stay_admitted(ns):
    source = 'fn f() -> Str = """echo ${HOME}"""'
    assert ns["admit_src"](source) == ""
    assert ns["admit_ambient"](source, "") == ""


def test_a_backtick_template_reaches_the_later_checks_unchanged(ns):
    source = "fn f() -> Str = `hi ${name}`"
    assert ns["admit_src"](source).startswith("G1|")
    assert ns["admit_ambient"](source, "") == ns["admit_src"](source)


def test_compile_to_into_reports_the_dollar_refusal(compile_rvl):
    source = 'fn f() -> Str { return "hi ${name}" }'
    assert compile_rvl["compile_to_into"](source, "py", "") == (
        "REFUSED|" + DOLLAR_WIRE
    )

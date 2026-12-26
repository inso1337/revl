"""Issue #4450: the self-host gate refuses a duplicate top-level `fn` name.

The reference's `_lower_fns` name scan refuses a second module `fn` of one
name in the same file — "duplicate function `f`" at the second declaration's
line — and aborts before any body is lowered, so the refusal rides alone ahead
of the fn binding discipline. The self-host gate had no such scan: it admitted
the program and the python tier emitted two `def f`, the later silently
shadowing the earlier. `dup_fn_scan` (selfhost/lower.rvl) now ports the
same-file half, fail-fast between `_check_verified_totality` and the fn
binding walk, exactly where the reference's name scan sits. The cross-file
case names both absolute paths and remains a LEFT OUT, as the extern
duplicate already is.

The wire assertions are direct rather than through `_classify`, so the
red-before receipt measures the gate itself: on the base ref `admit_src`
returns "" (admitted) and every refusal assertion below fails.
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

DUP = "G6|duplicate function `f`"

REPRODUCER = (
    "fn f() -> Int { return 1 }\n"
    "fn f() -> Int { return 2 }\n"
    "fn g() -> Int { return f() }\n"
)


@pytest.fixture(scope="module")
def ns():
    return lower_oracle._exec_emitted()


@pytest.fixture(scope="module")
def compile_rvl():
    import test_selfhost_compile as tc

    return tc._exec_selfhost("selfhost/compile.rvl")


def test_the_reference_refuses_the_duplicate_at_the_second_line():
    try:
        compile_source(REPRODUCER, "candidate.rvl")
    except RevlError as error:
        assert error.message == "duplicate function `f`"
        assert error.line == 2
    else:
        pytest.fail("the reference must refuse a duplicate module fn")


def test_admit_src_refuses_the_duplicate(ns):
    assert ns["admit_src"](REPRODUCER) == DUP


def test_admit_ambient_agrees_with_admit_src(ns):
    assert ns["admit_ambient"](REPRODUCER, "") == ns["admit_src"](REPRODUCER) == DUP


def test_admit_all_carries_the_second_declaration_line(ns):
    source = "fn f() -> Int { return 1 }\n\n\nfn f() -> Int { return 2 }\n"
    assert ns["admit_all"](source) == "4|G6|duplicate function `f`"


def test_the_first_duplicate_in_declaration_order_wins(ns):
    source = (
        "fn a() -> Int { return 1 }\n"
        "fn b() -> Int { return 2 }\n"
        "fn a() -> Int { return 3 }\n"
        "fn b() -> Int { return 4 }\n"
    )
    assert ns["admit_src"](source) == "G6|duplicate function `a`"


def test_an_extern_of_the_same_name_keeps_fn_extern_scans_verdict(ns):
    source = (
        "fn f(x: Int) -> Int { return x + 1 }\n"
        "extern pure fn f(x: Int) -> Int = @py { return x }\n"
    )
    verdict = ns["admit_src"](source)
    assert verdict.startswith("G6|")
    assert "is already declared as" in verdict


def test_compile_to_refuses_instead_of_emitting_two_defs(compile_rvl):
    assert compile_rvl["compile_to"](REPRODUCER, "py") == "REFUSED|" + DUP

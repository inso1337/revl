"""Issue #4650: the self-host gate refuses a bare host-root constructor
reference used as an undo-less `effect` (`component e { effect Map }`).

The reference's parser defers a bare name and `_lower_effect_step` refuses it
under G4 — "effect has no `undo` and `Map` is not pure" — while the selfhost
gate's `effect_no_undo_scan` only saw dotted acquisition heads
(`es_dotted_acq` demands a `.` after the head ident) and the called `local`
extern form, so it admitted the bare constructor reference: a FAIL-OPEN. The
scan now refuses a clean bare host-root name (`is_host_root`: Map, Pool, Job,
Stream) with the same generic sentence, at the same pps phase the dotted twin
rides. Builtin type names are not values (T1 on both sides), undeclared names
still fall through to G1, and the extern classes keep their own wordings — the
witnessed/acquire declared-inverse sentences and the bare plain-fn/pure-extern
twins remain open (see the issue comment for the probed matrix).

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

REPRODUCER = "component e { effect Map }"
GENERIC = "G4|effect has no `undo` and `Map` is not pure"


@pytest.fixture(scope="module")
def ns():
    return lower_oracle._exec_emitted()


@pytest.fixture(scope="module")
def compile_rvl():
    import test_selfhost_compile as tc

    return tc._exec_selfhost("selfhost/compile.rvl")


def test_the_reference_refuses_the_bare_constructor():
    try:
        compile_source(REPRODUCER, "candidate.rvl")
    except RevlError as error:
        assert error.code == "G4"
        assert error.message == "effect has no `undo` and `Map` is not pure"
        assert error.line == 1
    else:
        pytest.fail("the reference must refuse a bare host-root effect")


def test_admit_src_refuses_the_bare_constructor(ns):
    assert ns["admit_src"](REPRODUCER) == GENERIC


def test_every_host_root_takes_the_generic_wording(ns):
    for root in ["Map", "Pool", "Job", "Stream"]:
        source = "component e { effect " + root + " }"
        assert ns["admit_src"](source) == (
            "G4|effect has no `undo` and `" + root + "` is not pure")


def test_the_called_form_keeps_agreeing(ns):
    # The issue's control: both sides already refuse `effect Map.new()`.
    assert ns["admit_src"]("component e { effect Map.new() }") == (
        "G4|effect has no `undo` and `Map.new` is not pure")


def test_an_undeclared_bare_name_still_falls_through_to_g1(ns):
    assert ns["admit_src"]("component e { effect zzz }") == (
        "G1|`zzz` is not a declared requirement of e")


def test_a_builtin_type_name_is_not_a_value_on_both_sides(ns):
    assert ns["admit_src"]("component e { effect Str }") == (
        "T1|`Str` is a builtin type, not a value")


def test_a_record_constructor_name_still_falls_through_to_g1(ns):
    source = "type W = { path: Str }\ncomponent e { effect W }"
    assert ns["admit_src"](source) == "G1|`W` is not a declared requirement of e"


def test_the_verified_and_let_forms_take_the_same_wording(ns):
    assert ns["admit_src"]("component e { verified effect Map }") == GENERIC
    assert ns["admit_src"]("component e { let x = effect Map }") == GENERIC


def test_a_non_clean_tail_is_left_to_the_other_scans(ns):
    # `effect Map["k"]` is an operator shape the reference's parser refuses
    # with its own rendering; this arm must not fire on it.
    verdict = ns["admit_src"]("component e { effect Map[\"k\"] }")
    assert verdict != GENERIC


def test_admit_all_rides_alone_with_line_zero(ns):
    # A pps-phase verdict aborts before collection and rides with line 0, as
    # the dotted twin already does.
    assert ns["admit_all"](REPRODUCER) == "0|" + GENERIC


def test_admit_ambient_agrees_with_admit_src(ns):
    assert ns["admit_ambient"](REPRODUCER, "") == ns["admit_src"](REPRODUCER) == GENERIC


def test_compile_to_refuses_instead_of_admitting(compile_rvl):
    assert compile_rvl["compile_to"](REPRODUCER, "py") == "REFUSED|" + GENERIC

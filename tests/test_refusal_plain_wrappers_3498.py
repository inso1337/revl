"""Issue #3498: a refusal's plain sentence survives every result that rewraps it.

`tests/test_untrusted_refusal_plain_3432.py` proves each author-facing raise
site passes a sentence. This file proves the sentence reaches the caller
through each wrapper a product reads instead of the raw `RevlError`:

* `gate.admit()` returns a `Verdict`: `plain` and `as_dict()["plain"]`, while
  `to_json()`, the cross-tier wire shape, is byte-identical to before;
* `Gate.admit()` returns an `AdmitResult`, built from `Session.admit`'s
  `AdmitVerdict`: both carry `plain`;
* `Gate.propose()` returns a `ProposeResult`: `plain` beside `rejection`;
* a `GateError` the facade raises over a refusal keeps `code` and `plain`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))
_BACKEND = _ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from revl import gate  # noqa: E402
from revl.admit_profile import AdmissionProfile  # noqa: E402
from revl.compiler import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="a loaded gate is a runtime property: needs cordis-py "
           "(`sh backends/python/setup.sh`)")

_BASE = ("service Kv { fn get(k: Str) -> Str }\n"
         "component Store provides kv: Kv { provide kv { fn get(k) = k } }\n")

_HOLE = ("service Kv2 { fn get(k: Str) -> Str }\n"
         "component Draft provides kv2: Kv2 {\n"
         '  provide kv2 { fn get(k) = hole "look it up" }\n'
         "}\n")

_ESCAPING_USE = 'use "../outside.rvl" as outside\n' + _HOLE.replace(
    'hole "look it up"', "k")

_EXTERN = ("service Compute { fn run(x: Str) -> Str }\n"
           "extern pure fn peek(x: Str) -> Str = @py { return x }\n"
           "component C provides compute: Compute {\n"
           "  provide compute { fn run(x) = peek(x) }\n"
           "}\n")

_PLACEHOLDER = _BASE.replace(
    "provide kv {", "isolate kv in realm(?tenant)\n  provide kv {")

_HOLE_PLAIN = ("This change is not finished: `hole \"look it up\"` on line 3 "
               "still has to be written, so fill in every `hole` before "
               "sending it.")
_USE_PLAIN = ("This change may only import files kept beside it: "
              "`use \"../outside.rvl\"` reaches outside, so send that file "
              "with the change, or use an installed module by its usual name.")


@pytest.fixture
def live_gate():
    """One loaded `Gate`, always closed (one gate per process)."""
    from revl.gate import Gate
    opened = Gate()
    try:
        yield opened
    finally:
        try:
            opened.abort()
        except Exception:
            pass
        opened.close()


# ---------------------------------------------------- the raise sites, live

def test_an_escaping_use_refusal_carries_its_sentence_and_a_code():
    with pytest.raises(RevlError) as refused:
        compile_source(_ESCAPING_USE, "turn.rvl",
                       modules={"beside.rvl": "fn one() -> Int { return 1 }\n"},
                       profile=AdmissionProfile.untrusted_author(()))
    assert "admission confinement" in refused.value.message
    assert refused.value.code == "G8"
    assert refused.value.plain == _USE_PLAIN


def test_an_unbound_placeholder_refusal_carries_its_sentence():
    with pytest.raises(RevlError) as refused:
        compile_source(_PLACEHOLDER, "turn.rvl")
    assert refused.value.code == "G2"
    assert "`?tenant`" in refused.value.plain


def test_a_retention_label_with_no_rule_carries_its_sentence():
    with pytest.raises(RevlError) as refused:
        compile_source('fn keep(x: Retained[Str]) -> Str { return "" }\n',
                       "turn.rvl")
    assert "with no retention policy" in refused.value.message
    assert refused.value.code == "G-RETAIN"
    assert "`keep`" in refused.value.plain


def test_an_unchecked_input_flow_refusal_carries_its_sentence():
    from revl.compiler import compile_files
    with pytest.raises(RevlError) as refused:
        compile_files([str(_ROOT / "examples" / "rejections"
                           / "g9_closure_capture_launders_taint.rvl")])
    assert refused.value.code == "G9"
    assert refused.value.plain == (
        "`run` would act on input nobody has checked yet: check it first "
        "with a check you have been given, then pass on the checked value.")


def test_a_sentence_naming_a_second_fact_is_built():
    """`derives <kind> of <input>` names the kind too: the table's builder
    takes it beside the author's own name."""
    source = ('retention customer_pii {\n'
              '  until: "2099-01-01T00:00:00Z"\n'
              '  residence: "eu"\n'
              '  deleters: dpo, subject\n'
              '  derivatives: embedding\n'
              '}\n'
              'fn embed(x: Retained[Str, customer_pii]) -> Str '
              'derives telepathy of x { return x }\n')
    with pytest.raises(RevlError) as refused:
        compile_source(source, "turn.rvl")
    assert refused.value.code == "G-RETAIN"
    assert refused.value.plain.startswith(
        "`embed` says it makes a `telepathy` copy")


# ------------------------------------------ gate.admit -> Verdict (no runtime)

def test_the_module_admit_verdict_carries_the_sentence():
    verdict = gate.admit(_HOLE)
    assert verdict.admitted is False and verdict.code == "T3"
    assert verdict.plain == _HOLE_PLAIN
    assert verdict.as_dict()["plain"] == _HOLE_PLAIN


def test_the_wire_shape_is_unchanged_by_the_sentence():
    """`to_json()` is byte-equal to the native gate's on the refused arm, and
    the native gate carries no sentence, so the field stays out of it."""
    verdict = gate.admit(_HOLE)
    assert verdict.to_json() == (
        '{"verdict":"refused","admitted":false,"code":"T3","message":'
        + json.dumps(verdict.message, ensure_ascii=False,
                     separators=(",", ":")) + "}")
    assert list(json.loads(verdict.to_json())) == [
        "verdict", "admitted", "code", "message"]


def test_an_admitted_verdict_has_no_sentence():
    verdict = gate.admit(_BASE)
    assert verdict.admitted is True
    assert verdict.as_dict()["plain"] is None


# ------------------------- Gate.admit -> AdmitResult, Session.admit -> verdict

@needs_cordis
def test_the_gate_admit_result_carries_the_sentence(live_gate):
    live_gate.load(_BASE)
    result = live_gate.admit(_ESCAPING_USE)
    assert result.admitted is False and result.code == "G8"
    assert result.plain == _USE_PLAIN
    assert result.as_dict()["plain"] == _USE_PLAIN


@needs_cordis
def test_the_session_admit_verdict_carries_the_sentence(live_gate):
    live_gate.load(_BASE)
    verdict = live_gate._session.admit(_EXTERN, [])
    assert verdict.admitted is False and verdict.code == "G8"
    assert verdict.plain and "`peek`" in verdict.plain
    assert verdict.as_dict()["plain"] == verdict.plain


@needs_cordis
def test_a_turn_that_would_replace_a_running_component_says_so_plainly(
        live_gate):
    live_gate.load(_BASE)
    result = live_gate.admit(_BASE)
    assert result.admitted is False and result.code == "G2"
    assert result.plain and "`Store`" in result.plain


# ----------------------------------------------- Gate.propose -> ProposeResult

@needs_cordis
def test_the_propose_result_carries_the_sentence(live_gate):
    live_gate.load(_BASE)
    result = live_gate.propose(_EXTERN)
    assert result.admitted is False and result.code == "G8"
    assert result.rejection["plain"]
    assert result.plain == result.rejection["plain"]
    assert result.as_dict()["plain"] == result.plain


# ------------------------------------------------------------------ GateError

def test_gate_error_rewraps_a_refusal_with_its_code_and_sentence():
    error = RevlError("turn.rvl", 1, "refused", code="G2", plain="Say so.")
    wrapped = gate.GateError.from_refusal(error)
    assert str(wrapped) == str(error)
    assert (wrapped.code, wrapped.plain) == ("G2", "Say so.")
    # the facade's own refusals name neither
    assert gate.GateError("nothing is loaded").plain is None


@needs_cordis
def test_a_refused_load_raises_a_gate_error_with_the_sentence(live_gate):
    with pytest.raises(gate.GateError) as refused:
        live_gate.load(_PLACEHOLDER)
    assert refused.value.code == "G2"
    assert refused.value.plain and "`?tenant`" in refused.value.plain

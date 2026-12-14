"""An `endorse` clears the value it returns, not the parameter it was given.

`endorse[<origin>](v, reason = ...)` is an expression: its RESULT is `v` with
`<origin>` cleared, and `v` itself is unchanged. Inside one body the checker
always read it that way. Across a call it did not. Signature inference
recorded "this body endorses parameter i for `<origin>`" as a fact about the
PARAMETER, and every call site then subtracted the origin from that argument
on every path to the return. So a helper that endorsed its parameter, dropped
the result and returned the parameter looked to its callers like a
declassifier:

    endorse[fs] fn f(m: Str) -> Str {
      let ignored = endorse[fs](m, reason = "...")
      return m
    }
    ... emit run("make " + f(manifest))          // compiled

The same held when the `endorse` sat under a branch that never ran, when the
body branched on the parameter after the endorse, and when the parameter was
joined back onto the endorse result. Each of those returns a value that did
not go through the endorse, so each keeps the argument's taint and is refused
at the sink (G9).

What stays admitted is exactly the endorsed value: the endorse result
returned directly, bound and returned, or joined with a clean literal.
"""

from __future__ import annotations

import pytest

from revl import RevlError
from revl.admit_profile import AdmissionProfile
from revl.compiler import compile_source
from revl.diagnostics import classify

_EXTERNS = (
    'extern emission[fs] fn read_file(p: Str) -> Untrusted[Str] '
    '= @py { return "" }\n'
    'extern emission[web] fn fetch(u: Str) -> Untrusted[Str] '
    '= @py { return "" }\n'
    'extern emission[shell] fn run(cmd: Trusted[Str]) = @py { return }\n'
)

_REASON = 'reason = "the manifest names a build target"'


def _program(helper: str, call: str = "f(manifest)") -> str:
    """`helper` declares `f`; the component reads an untrusted manifest and
    hands `call` to a shell sink."""
    return (
        _EXTERNS + helper + "\n"
        "service Ops { emission fn go(p: Str) }\n"
        "component Agent provides ops: Ops {\n"
        "  provide ops { fn go(p) {\n"
        "    let manifest = emit read_file(p)\n"
        f'    emit run("make " + {call})\n'
        "  } }\n"
        "}\n")


def _profiles():
    return [pytest.param(None, id="default"),
            pytest.param(AdmissionProfile(taint_strict=True), id="taint-strict")]


def _refused_g9(src: str, name: str, profile) -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, name, profile=profile)
    assert classify(excinfo.value)["code"] == "G9"
    assert "fs" in excinfo.value.message
    return excinfo.value


# --- the parameter keeps its taint -------------------------------------------

@pytest.mark.parametrize("profile", _profiles())
def test_an_endorse_whose_result_is_dropped_clears_nothing(profile):
    """The headline shape: the body endorses the parameter, ignores the result
    and returns the parameter."""
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  let ignored = endorse[fs](m, {_REASON})\n"
        "  return m\n"
        "}")
    _refused_g9(src, "endorse_dropped.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_an_endorse_under_a_branch_does_not_clear_the_returned_parameter(profile):
    """The `endorse` sits under `if (k)` and the call passes `false`: it is
    not on the path the returned value took, whatever `k` is."""
    src = _program(
        "endorse[fs] fn f(m: Str, k: Bool) -> Str {\n"
        f"  if (k) {{ let ignored = endorse[fs](m, {_REASON}) }}\n"
        "  return m\n"
        "}",
        call="f(manifest, false)")
    _refused_g9(src, "endorse_under_if.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_branch_on_the_parameter_after_an_endorse_keeps_its_taint(profile):
    """The body endorses the parameter and then branches on the PARAMETER. The
    literal it returns was chosen by the unendorsed value."""
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  let e = endorse[fs](m, {_REASON})\n"
        '  if (m == "release") { return "release" }\n'
        '  return "all"\n'
        "}")
    _refused_g9(src, "endorse_then_branch.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_the_parameter_joined_onto_the_endorse_result_is_refused(profile):
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  let e = endorse[fs](m, {_REASON})\n"
        "  return m + e\n"
        "}")
    _refused_g9(src, "endorse_joined_raw.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_branch_between_the_endorse_result_and_the_parameter_is_refused(profile):
    """One arm returns the endorse result, the other the parameter: the result
    of the call may be either."""
    src = _program(
        "endorse[fs] fn f(m: Str, k: Bool) -> Str {\n"
        f"  let e = endorse[fs](m, {_REASON})\n"
        "  if (k) { return e }\n"
        "  return m\n"
        "}",
        call="f(manifest, true)")
    _refused_g9(src, "endorse_branch_choice.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_service_operation_that_drops_its_endorse_clears_nothing(profile):
    """The same shape behind a service seam: the provide method endorses its
    parameter, drops the result and returns the parameter."""
    src = (
        _EXTERNS
        + "service Wash { emission endorse[fs] fn clean(s: Str) -> Str }\n"
        "service Ops { emission fn go(p: Str) }\n"
        "component Washer provides w: Wash {\n"
        "  provide w { fn clean(s) {\n"
        f"    let ignored = endorse[fs](s, {_REASON})\n"
        "    return s\n"
        "  } }\n"
        "}\n"
        "component Agent requires w: Wash provides ops: Ops {\n"
        "  provide ops { fn go(p) {\n"
        "    let manifest = emit read_file(p)\n"
        "    let c = emit w.clean(manifest)\n"
        "    emit run(c)\n"
        "  } }\n"
        "}\n")
    _refused_g9(src, "endorse_dropped_service.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_an_endorse_does_not_clear_a_foreign_origin_joined_with_a_parameter(profile):
    """`endorse[fs]` over a value that joins the parameter with a `web` page
    the body fetched itself clears `fs` only. The `web` origin is not the
    parameter's, so it stays on the result whatever the argument is."""
    src = (
        _EXTERNS
        + "service Wash { emission endorse[fs] fn clean(s: Str) -> Str }\n"
        "service Ops { emission fn go(p: Str) }\n"
        "component Washer provides w: Wash {\n"
        "  provide w { fn clean(s) {\n"
        "    let page = emit fetch(s)\n"
        f"    return endorse[fs](s + page, {_REASON})\n"
        "  } }\n"
        "}\n"
        "component Agent requires w: Wash provides ops: Ops {\n"
        "  provide ops { fn go(p) {\n"
        '    let c = emit w.clean("index")\n'
        "    emit run(c)\n"
        "  } }\n"
        "}\n")
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "endorse_foreign_join.rvl", profile=profile)
    assert classify(excinfo.value)["code"] == "G9"
    assert "web" in excinfo.value.message


# --- a body-minted origin the parameter's declaration also seeds -------------
# A parameter declared `Untrusted[T]` (`Secret[T]`) carries `input`
# (`confidential`) inside its body. A pure source called in the body mints the
# same origin. The endorse drops the parameter's seed, which stands for the
# argument, and must keep what the body minted: with a plain `Str` parameter
# these two were already refused.

_PURE_SOURCES = (
    "extern pure fn pagep(x: Str) -> Untrusted[Str] = @py { return x }\n"
    "extern pure fn secp(x: Str) -> Secret[Str] = @py { return x }\n"
    "extern emission[log] fn logit(m: Str) -> Int = @py { return 0 }\n"
)


@pytest.mark.parametrize("profile", _profiles())
def test_an_endorse_keeps_a_minted_origin_equal_to_the_parameter_seed(profile):
    src = _program(
        _PURE_SOURCES
        + "endorse[fs] fn f(s: Untrusted[Str]) -> Str {\n"
        '  let t = pagep("x")\n'
        f"  return endorse[fs](s + t, {_REASON})\n"
        "}")
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "endorse_seed_input.rvl", profile=profile)
    assert classify(excinfo.value)["code"] == "G9"
    assert "input" in excinfo.value.message


@pytest.mark.parametrize("profile", _profiles())
def test_an_endorse_keeps_a_minted_secret_equal_to_the_parameter_seed(profile):
    src = (
        _EXTERNS + _PURE_SOURCES
        + "endorse[fs] fn f(s: Secret[Str]) -> Str {\n"
        '  let t = secp("x")\n'
        f"  return endorse[fs](s + t, {_REASON})\n"
        "}\n"
        "service Ops { emission fn go(p: Str) }\n"
        "component Agent provides ops: Ops {\n"
        "  provide ops { fn go(p) {\n"
        '    emit logit(f("lit"))\n'
        "  } }\n"
        "}\n")
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "endorse_seed_secret.rvl", profile=profile)
    assert classify(excinfo.value)["code"] == "G-SECRET-FLOW"


@pytest.mark.parametrize("profile", _profiles())
def test_an_endorse_of_a_declared_untrusted_parameter_alone_is_admitted(profile):
    """Control for the two above: with nothing minted in the body, the seed
    stands for the argument, and the argument's `fs` is what the endorse
    clears."""
    src = _program(
        "endorse[fs] fn f(s: Untrusted[Str]) -> Str {\n"
        f"  return endorse[fs](s, {_REASON})\n"
        "}")
    compile_source(src, "endorse_seed_alone.rvl", profile=profile)


# --- the endorse result shares the return with a value it did not make -------
# Each body returns the endorse result on one path and, on another, a value
# chosen or built from the raw parameter. The call's result may be that value,
# so the argument's taint stays on it.

@pytest.mark.parametrize("profile", _profiles())
def test_a_guard_on_the_parameter_before_the_endorse_is_refused(profile):
    """`"all"` is chosen by a branch on the raw parameter."""
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        '  if (m == "") { return "all" }\n'
        f"  return endorse[fs](m, {_REASON})\n"
        "}")
    _refused_g9(src, "endorse_guard.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_guard_on_the_endorse_result_is_admitted(profile):
    """The way out of the guard above: endorse the value the condition reads."""
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  let e = endorse[fs](m, {_REASON})\n"
        '  if (e == "") { return "all" }\n'
        "  return e\n"
        "}")
    compile_source(src, "endorse_guard_endorsed.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_match_on_the_parameter_around_the_endorse_is_refused(profile):
    """The `None` arm's `""` is chosen by a match on the raw parameter."""
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        "  return match Some(m) {\n"
        f"    Some(v) => endorse[fs](v, {_REASON}),\n"
        '    None => ""\n'
        "  }\n"
        "}")
    _refused_g9(src, "endorse_match.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_recursion_whose_base_case_returns_the_endorse_result_is_refused(profile):
    """The recursive call is a call of an endorsing helper, and only a direct
    call of one gets the origin cleared."""
    src = _program(
        "endorse[fs] fn f(m: Str, n: Int) -> Str {\n"
        f"  if (n == 0) {{ return endorse[fs](m, {_REASON}) }}\n"
        "  return f(m, n - 1)\n"
        "}",
        call="f(manifest, 3)")
    _refused_g9(src, "endorse_recursion.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_mutual_recursion_whose_base_case_returns_the_endorse_result_is_refused(
        profile):
    src = _program(
        "endorse[fs] fn f(m: Str, n: Int) -> Str {\n"
        f"  if (n == 0) {{ return endorse[fs](m, {_REASON}) }}\n"
        "  return h(m, n - 1)\n"
        "}\n"
        "endorse[fs] fn h(m: Str, n: Int) -> Str {\n"
        "  return f(m, n)\n"
        "}",
        call="f(manifest, 3)")
    _refused_g9(src, "endorse_mutual_recursion.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_an_index_into_a_list_of_the_endorse_result_and_the_parameter_is_refused(
        profile):
    """A list element is read as the join of the list."""
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  let e = endorse[fs](m, {_REASON})\n"
        "  return [e, m][0]\n"
        "}")
    _refused_g9(src, "endorse_list_index.rvl", profile)


# --- the endorsed value is clean ---------------------------------------------

@pytest.mark.parametrize("profile", _profiles())
def test_the_endorse_result_returned_directly_is_admitted(profile):
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  return endorse[fs](m, {_REASON})\n"
        "}")
    compile_source(src, "endorse_returned.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_let_bound_endorse_result_returned_is_admitted(profile):
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  let e = endorse[fs](m, {_REASON})\n"
        "  return e\n"
        "}")
    compile_source(src, "endorse_let_returned.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_the_endorse_result_joined_with_a_literal_is_admitted(profile):
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  let e = endorse[fs](m, {_REASON})\n"
        '  return e + ".target"\n'
        "}")
    compile_source(src, "endorse_plus_literal.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_branch_on_the_endorse_result_is_admitted(profile):
    """The choice was made by the endorsed value, so the chosen literal is as
    clean as the endorse result."""
    src = _program(
        "endorse[fs] fn f(m: Str) -> Str {\n"
        f"  let e = endorse[fs](m, {_REASON})\n"
        '  if (e == "release") { return "release" }\n'
        '  return "all"\n'
        "}")
    compile_source(src, "endorse_result_branch.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_an_endorse_of_an_endorse_result_clears_both_origins(profile):
    """Two scoped endorses in a row: the result has both origins cleared, and
    a value carrying both is admitted."""
    src = (
        _EXTERNS
        + "endorse[fs, web] fn f(m: Str) -> Str {\n"
        f"  let a = endorse[fs](m, {_REASON})\n"
        f"  return endorse[web](a, {_REASON})\n"
        "}\n"
        "service Ops { emission fn go(p: Str) }\n"
        "component Agent provides ops: Ops {\n"
        "  provide ops { fn go(p) {\n"
        "    let manifest = emit read_file(p)\n"
        "    let page = emit fetch(p)\n"
        "    emit run(f(manifest + page))\n"
        "  } }\n"
        "}\n")
    compile_source(src, "endorse_twice.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_one_endorse_of_two_origins_still_refuses_the_other(profile):
    """The pair of the test above with the second endorse removed."""
    src = (
        _EXTERNS
        + "endorse[fs, web] fn f(m: Str) -> Str {\n"
        f"  return endorse[fs](m, {_REASON})\n"
        "}\n"
        "service Ops { emission fn go(p: Str) }\n"
        "component Agent provides ops: Ops {\n"
        "  provide ops { fn go(p) {\n"
        "    let manifest = emit read_file(p)\n"
        "    let page = emit fetch(p)\n"
        "    emit run(f(manifest + page))\n"
        "  } }\n"
        "}\n")
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "endorse_once_of_two.rvl", profile=profile)
    assert classify(excinfo.value)["code"] == "G9"
    assert "web" in excinfo.value.message


# --- controls: refused before and after --------------------------------------

@pytest.mark.parametrize("profile", _profiles())
def test_an_endorse_of_a_different_parameter_is_refused(profile):
    src = _program(
        "endorse[fs] fn f(m: Str, other: Str) -> Str {\n"
        f"  let e = endorse[fs](other, {_REASON})\n"
        "  return m\n"
        "}",
        call='f(manifest, "x")')
    _refused_g9(src, "endorse_other_param.rvl", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_an_undeclared_endorse_is_refused(profile):
    src = _program(
        "fn f(m: Str) -> Str {\n"
        f"  return endorse[fs](m, {_REASON})\n"
        "}")
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "endorse_undeclared.rvl", profile=profile)
    assert classify(excinfo.value)["code"] == "G9"
    assert "undeclared declassification" in excinfo.value.message


# --- controls: the confidential origin ---------------------------------------
# A `Secret[T]` value enters a helper only through a parameter DECLARED
# `Secret[T]`, and that declaration marks the parameter confidential inside the
# body whatever the argument is. So these two held before the change as well;
# they pin that the rule reads the same for G-SECRET-FLOW as for G9.

_SECRET_EXTERNS = (
    "extern emission[payment.charge] fn charge(a: Str) -> Secret[Str] "
    "= @py { return a }\n"
    "extern emission[log] fn logit(m: Str) -> Int = @py { return 0 }\n"
)


def _secret_program(helper: str) -> str:
    return (
        _SECRET_EXTERNS + helper + "\n"
        "service Ops { emission fn go(p: Str) }\n"
        "component Agent provides ops: Ops {\n"
        "  provide ops { fn go(p) {\n"
        "    let token = emit charge(p)\n"
        "    emit logit(f(token))\n"
        "  } }\n"
        "}\n")


@pytest.mark.parametrize("profile", _profiles())
def test_a_dropped_confidential_endorse_clears_nothing(profile):
    src = _secret_program(
        "endorse[confidential] fn f(s: Secret[Str]) -> Str {\n"
        f"  let ignored = endorse[confidential](s, {_REASON})\n"
        "  return s\n"
        "}")
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "confidential_dropped.rvl", profile=profile)
    assert classify(excinfo.value)["code"] == "G-SECRET-FLOW"


@pytest.mark.parametrize("profile", _profiles())
def test_a_returned_confidential_endorse_result_is_admitted(profile):
    src = _secret_program(
        "endorse[confidential] fn f(s: Secret[Str]) -> Str {\n"
        f"  return endorse[confidential](s, {_REASON})\n"
        "}")
    compile_source(src, "confidential_returned.rvl", profile=profile)

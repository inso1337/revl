"""A component state world read by its bare name carries what was written
into it.

A state world (`let store = effect Map.new() undo store.drop()`) is shared by
every provide method of its component, and the checker keeps one taint per
world: the join of everything any method wrote. A read through a method call
(`store.get(k)`) always took that taint. A read of the world by its BARE NAME
did not: a method body looked the name up among its own bindings, found
nothing, and read it clean. So a method could return the world, bind it to a
local, or hand it to a helper, and whatever the world held left without its
taint:

    fn stash(url) { let page = emit fetch(url)  effect store.insert("k", page) ... }
    fn go(k)      { emit run(dump(store)) }          // compiled

The bare name now reads the world's taint, in a method body and in the
activation body alike. A parameter of the same name still hides the world.
"""

from __future__ import annotations

import pytest

from revl import RevlError
from revl.admit_profile import AdmissionProfile
from revl.compiler import compile_source
from revl.diagnostics import classify

_EXTERNS = (
    "extern emission[web] fn fetch(u: Str) -> Untrusted[Str] = @py { return u }\n"
    "extern emission[shell] fn run(cmd: Trusted[Str]) = @py { return }\n"
    "extern emission[shell] fn run_all(cmds: Trusted[Map[Str, Str]]) "
    "= @py { return }\n"
    "extern emission[payment.charge] fn charge(a: Str) -> Secret[Str] "
    "= @py { return a }\n"
    "extern emission[log] fn logit(m: Str) -> Int = @py { return 0 }\n"
    'extern pure fn dump(m: Map[Str, Str]) -> Str = @py { return "" }\n'
)

_STASH_UNTRUSTED = ('let page = emit fetch(url)  '
                    'effect store.insert("k", page)  undo store.remove("k")')
_STASH_SECRET = ('let token = emit charge(url)  '
                 'effect store.insert("k", token)  undo store.remove("k")')
_STASH_CLEAN = 'effect store.insert("k", "safe")  undo store.remove("k")'


def _component(go: str, stash: str, go_sig: str = "emission fn go(k: Str)",
               go_params: str = "k", activation: str = "") -> str:
    """One component with a state world `store`: `stash` writes into it, and
    `go` is the method under test. `activation` is more of the activation
    body, after the world is bound."""
    return (
        _EXTERNS
        + f"service Ops {{ emission fn stash(url: Str)  {go_sig} }}\n"
        "component Agent provides ops: Ops {\n"
        "  let store = effect Map.new() undo store.drop()\n"
        + (f"  {activation}\n" if activation else "")
        + "  provide ops {\n"
        f"    fn stash(url) {{ {stash} }}\n"
        f"    fn go({go_params}) {{ {go} }}\n"
        "  }\n"
        "}\n")


def _profiles():
    return [pytest.param(None, id="default"),
            pytest.param(AdmissionProfile(taint_strict=True), id="taint-strict")]


def _refused(src: str, code: str, profile) -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, "state_bare.rvl", profile=profile)
    assert classify(excinfo.value)["code"] == code
    return excinfo.value


# --- an untrusted world -------------------------------------------------------

@pytest.mark.parametrize("profile", _profiles())
def test_a_bare_world_handed_to_a_helper_reaches_the_sink_tainted(profile):
    src = _component("emit run(dump(store))", _STASH_UNTRUSTED)
    err = _refused(src, "G9", profile)
    assert "web" in err.message


@pytest.mark.parametrize("profile", _profiles())
def test_a_bare_world_bound_to_a_local_keeps_its_taint(profile):
    src = _component("let s = store  emit run(dump(s))", _STASH_UNTRUSTED)
    err = _refused(src, "G9", profile)
    assert "web" in err.message


@pytest.mark.parametrize("profile", _profiles())
def test_a_bare_world_handed_to_a_trusted_sink_is_refused(profile):
    src = _component("emit run_all(store)", _STASH_UNTRUSTED)
    err = _refused(src, "G9", profile)
    assert "web" in err.message


@pytest.mark.parametrize("profile", _profiles())
def test_a_world_written_in_the_activation_body_reads_tainted_by_name(profile):
    """The activation body puts a fetched page into the world; no method
    writes anything tainted. The bare read in `go` still carries `web`."""
    src = _component(
        "emit run(dump(store))", _STASH_CLEAN,
        activation='effect store.insert("a", emit fetch("u")) '
                   'undo store.remove("a")')
    err = _refused(src, "G9", profile)
    assert "web" in err.message


# --- a confidential world -----------------------------------------------------

@pytest.mark.parametrize("profile", _profiles())
def test_a_bare_secret_world_returned_from_a_provide_method_is_refused(profile):
    src = _component("return store", _STASH_SECRET,
                     go_sig="emission fn go(k: Str) -> Map[Str, Str]")
    _refused(src, "G-SECRET-FLOW", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_bare_secret_world_handed_to_a_host_call_is_refused(profile):
    src = _component("emit logit(dump(store))", _STASH_SECRET)
    _refused(src, "G-SECRET-FLOW", profile)


# --- controls: the same verdict before and after -----------------------------

@pytest.mark.parametrize("profile", _profiles())
def test_a_read_through_a_method_call_was_and_stays_refused(profile):
    src = _component("let v = store.get(k)  emit run(v)", _STASH_UNTRUSTED)
    _refused(src, "G9", profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_bare_world_only_clean_values_went_into_stays_clean(profile):
    src = _component("emit run(dump(store))", _STASH_CLEAN)
    compile_source(src, "state_bare_clean.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_clean_bare_world_returned_from_a_provide_method_is_admitted(profile):
    src = _component("return store", _STASH_CLEAN,
                     go_sig="emission fn go(k: Str) -> Map[Str, Str]")
    compile_source(src, "state_bare_clean_return.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_parameter_named_like_the_world_hides_it(profile):
    """`go`'s parameter is called `store`. Inside `go` the name is the
    parameter, a plain clean `Str`, and not the tainted world."""
    src = _component("emit run(store)", _STASH_UNTRUSTED,
                     go_sig="emission fn go(store: Str)", go_params="store")
    compile_source(src, "state_bare_shadow.rvl", profile=profile)


@pytest.mark.parametrize("profile", _profiles())
def test_a_lambda_parameter_named_like_the_world_hides_it(profile):
    """Inside the lambda `store` is its own parameter, so `g("z")` is the
    clean literal and not the tainted world."""
    src = _component('let g = (store: Str) => store  emit run(g("z"))',
                     _STASH_UNTRUSTED)
    compile_source(src, "state_bare_lambda_shadow.rvl", profile=profile)

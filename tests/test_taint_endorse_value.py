"""Taint endorsement across a call hop (item 249 follow-up).

After #3994 an `endorse[<origin>]` clears only the value it returns, and the
clearing is origin-precise across a call boundary (`_Signature.clears`). Two
legitimate shapes were over-refused because during signature inference the
endorsed path contributed the caller's plain parameter marker, not an endorsed
marker for that parameter — so the enclosing fn's signature said its return
carries the parameter raw:

  * An endorsing helper called from inside another fn's body with that fn's
    parameter: `fn outer(m) { return clean(m) }` over `endorse[fs] fn clean(m)
    { return endorse[fs](m, ...) }`. `outer(manifest)` was refused at the
    caller though `clean(manifest)` directly is admitted.
  * Recursion whose step goes through the endorsing helper.

The fix records the callee's cleared origins against each parameter marker on
the argument during inference, so the clearing carries through the extra hop.
This is an over-refusal fix, not a leak: every laundering shape below — a
foreign origin through the helper, directly or across hops, flat or recursive —
must stay refused at G9.
"""

import pytest

from revl import RevlError
from revl.compiler import compile_source
from revl.diagnostics import classify

_PRELUDE = (
    "extern emission[fs] fn read_file(p: Str) -> Untrusted[Str] = @py { return \"\" }\n"
    "extern emission[web] fn fetch(url: Str) -> Untrusted[Str] = @py { return \"\" }\n"
    "extern emission[shell] fn run(cmd: Trusted[Str]) = @py { return }\n"
)

_CLEAN_FS = (
    "endorse[fs] fn clean(m: Str) -> Str {\n"
    "  return endorse[fs](m, reason = \"normalized\")\n"
    "}\n"
)

_WASH_WEB = (
    "endorse[web] fn wash(s: Str) -> Str {\n"
    "  return endorse[web](s, reason = \"parsed\")\n"
    "}\n"
)


def _agent(body: str) -> str:
    return (
        "service Ops { emission fn go(p: Str) }\n"
        "component Agent provides ops: Ops {\n"
        "  provide ops { fn go(p) {\n"
        + body
        + "\n  } }\n"
        "}\n"
    )


def _refused(src: str, name: str, origin: str) -> None:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, name)
    assert classify(excinfo.value)["code"] == "G9"
    assert origin in excinfo.value.message


# --- the newly-admitted shapes -------------------------------------------------


def test_endorsing_helper_called_from_another_fn_body_is_admitted():
    """`fn outer(m) { return clean(m) }` over `endorse[fs] fn clean(m) { return
    endorse[fs](m, ...) }`: the fs clearing carries through the extra hop, so
    `outer(manifest)` reaches the shell sink clean, exactly as `clean(manifest)`
    directly does."""
    src = _PRELUDE + _CLEAN_FS + (
        "fn outer(m: Str) -> Str {\n"
        "  return clean(m)\n"
        "}\n"
    ) + _agent(
        "    let manifest = emit read_file(p)\n"
        "    emit run(outer(manifest))")
    compile_source(src, "helper_hop.rvl")  # must not raise


def test_recursion_whose_step_goes_through_the_endorsing_helper_is_admitted():
    """The recursive step calls the endorsing helper on the parameter before
    recurring; the clearing carries through every iteration."""
    src = _PRELUDE + _CLEAN_FS + (
        "fn outer(m: Str, n: Int) -> Str {\n"
        "  if (n <= 0) { return clean(m) }\n"
        "  return outer(clean(m), n - 1)\n"
        "}\n"
    ) + _agent(
        "    let manifest = emit read_file(p)\n"
        "    emit run(outer(manifest, 3))")
    compile_source(src, "recur_hop.rvl")  # must not raise


def test_two_hop_chain_of_helpers_is_admitted():
    """The clearing carries through any number of hops, not just one."""
    src = _PRELUDE + _CLEAN_FS + (
        "fn middle(m: Str) -> Str {\n"
        "  return clean(m)\n"
        "}\n"
        "fn outer(m: Str) -> Str {\n"
        "  return middle(m)\n"
        "}\n"
    ) + _agent(
        "    let manifest = emit read_file(p)\n"
        "    emit run(outer(manifest))")
    compile_source(src, "two_hop.rvl")  # must not raise


# --- the laundering shapes that must stay refused -------------------------------


def test_foreign_origin_through_helper_called_from_another_fn_still_refuses():
    """`fs` data through a `endorse[web]` helper called from `outer` — the
    helper clears `web`, not `fs`, so the extra hop must not launder it."""
    src = _PRELUDE + _WASH_WEB + (
        "fn outer(m: Str) -> Str {\n"
        "  return wash(m)\n"
        "}\n"
    ) + _agent(
        "    let data = emit read_file(p)\n"
        "    emit run(outer(data))")
    _refused(src, "foreign_hop.rvl", "fs")


def test_foreign_origin_direct_call_still_refuses():
    """The one-hop control: `fs` through `endorse[web]` directly, no outer fn."""
    src = _PRELUDE + _WASH_WEB + _agent(
        "    let data = emit read_file(p)\n"
        "    emit run(wash(data))")
    _refused(src, "foreign_direct.rvl", "fs")


def test_second_origin_through_helper_called_from_another_fn_still_refuses():
    """A value carrying both `web` and `fs` through the helper via `outer`:
    `web` is cleared, `fs` still refuses at the sink."""
    src = _PRELUDE + _WASH_WEB + (
        "fn outer(m: Str) -> Str {\n"
        "  return wash(m)\n"
        "}\n"
    ) + _agent(
        "    let a = emit fetch(p)\n"
        "    let b = emit read_file(p)\n"
        "    let both = a + b\n"
        "    emit run(outer(both))")
    _refused(src, "second_origin_hop.rvl", "fs")


def test_foreign_origin_through_recursion_still_refuses():
    """Recursion whose step goes through a foreign-origin helper: the recursive
    hop must not launder `fs` through `endorse[web]`."""
    src = _PRELUDE + _WASH_WEB + (
        "fn outer(m: Str, n: Int) -> Str {\n"
        "  if (n <= 0) { return wash(m) }\n"
        "  return outer(wash(m), n - 1)\n"
        "}\n"
    ) + _agent(
        "    let data = emit read_file(p)\n"
        "    emit run(outer(data, 3))")
    _refused(src, "foreign_recur.rvl", "fs")


def test_foreign_origin_through_two_hop_chain_still_refuses():
    """Two hops of plain fns around a foreign-origin helper: the clearing (or
    lack of it) carries through every hop in both directions."""
    src = _PRELUDE + _WASH_WEB + (
        "fn middle(m: Str) -> Str {\n"
        "  return wash(m)\n"
        "}\n"
        "fn outer(m: Str) -> Str {\n"
        "  return middle(m)\n"
        "}\n"
    ) + _agent(
        "    let data = emit read_file(p)\n"
        "    emit run(outer(data))")
    _refused(src, "foreign_two_hop.rvl", "fs")

"""Issue #4465: in inference mode, a scoped `endorse[<origin>]` on a value
that also carries parameter markers dropped ALL concrete origins — including
origins the body itself minted — so a body-minted Secret/Untrusted laundered
through a mismatched endorse across the call boundary.

`_FlowChecker._endorse`'s infer-mode markers-present branch returned
`Taint(markers, ...)` — the parameter markers only. The comment's premise was
that the call site reconstructs the dropped concrete origins "from the real
argument", but a body-minted origin (a source called inside the body, e.g.
`card("sk-live")` minting `confidential`) is NOT on the argument: it vanished
from the signature's `mints`, and the call site saw a clean return.

The fix keeps every non-endorsed concrete origin that the body itself minted.
The declared seeds of the parameters whose markers flow into the value are
subtracted (those the call site does reconstruct from the real argument —
keeping them would re-introduce a declared origin the argument never carried,
which would refuse legitimate matching endorses), and the endorsed origin
itself is excluded, mirroring the enforcing pass's origin-precise residual.
The seed map reaches the checker from `_infer_signatures`, the only
construction site that builds an inference-mode checker.

Checked here, on the py tier:

* the issue's repro — a body-minted `Secret[Str]` laundered through a
  mismatched `endorse[web]` to a log sink — is refused with G-SECRET-FLOW
  (it compiled before);
* the G9 authority variant — a body-minted `Untrusted[Str]` laundered
  through a mismatched `endorse[web]` to a Trusted shell sink — is refused
  with G9 (it compiled before);
* the no-endorse control is refused identically before and after;
* a MATCHING endorse of a body-minted origin (`endorse[input]` over an
  `input`-minted value) still compiles — origin-precision preserved;
* a matching endorse of the argument's own origin (`endorse[web]` over a
  web-carried argument) still compiles — the declared-seed subtraction
  keeps this legitimate pattern admitted.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError  # noqa: E402
from revl.compiler import compile_source  # noqa: E402

#: The issue's repro, completed into a compilable program: a body-minted
#: Secret laundered through a mismatched endorse[web] across the call
#: boundary to a log sink.
BODY_MINTED_SECRET = '''\
extern pure fn card(a: Str) -> Secret[Str] = @py { return a }
extern emission[log] fn logit(m: Str) -> Int = @py { return 0 }
endorse[web] fn launder(x: Str) -> Str {
  let d = card("sk-live")
  return endorse[web](x + d, reason="prefix")
}
service Ops { emission[log] fn go(u: Str) -> Int }
component Agent provides ops: Ops {
  provide ops {
    fn go(u: Str) -> Int {
      emit logit(launder(u))
      return 1
    }
  }
}
'''

#: The no-endorse control: the same body-minted Secret with no endorse at
#: all — refused before and after.
NO_ENDORSE = BODY_MINTED_SECRET.replace(
    "return endorse[web](x + d, reason=\"prefix\")", "return x + d").replace(
    "endorse[web] fn launder", "fn launder")

#: The G9 authority variant: a body-minted Untrusted (an unscoped pure
#: extern return mints `input`) laundered through a mismatched endorse[web]
#: to a Trusted shell sink.
BODY_MINTED_UNTRUSTED = '''\
extern pure fn taint(u: Str) -> Untrusted[Str] = @py { return u }
extern emission[shell] fn run(c: Trusted[Str]) -> Int = @py { return 0 }
endorse[web] fn launder(x: Str) -> Str {
  let d = taint(x)
  return endorse[web](x + d, reason="prefix")
}
service Ops { emission[shell] fn go(u: Str) -> Int }
component Agent provides ops: Ops {
  provide ops {
    fn go(u: Str) -> Int {
      emit run(launder(u))
      return 1
    }
  }
}
'''

#: A MATCHING endorse of the body-minted origin: endorse[input] over the
#: `input`-minted value. Origin-precision means this still compiles.
MATCHING_BODY_MINT = BODY_MINTED_UNTRUSTED.replace(
    "endorse[web] fn launder", "endorse[input] fn launder").replace(
    "endorse[web](x + d, reason=\"prefix\")",
    "endorse[input](x + d, reason=\"prefix\")")

#: A matching endorse of the ARGUMENT's own origin: endorse[web] over a
#: web-carried argument. The param's declared `input` seed is not the
#: argument's origin, and subtracting it keeps this pattern admitted.
MATCHING_ARGUMENT = '''\
extern emission[web] fn fetch(u: Str) -> Untrusted[Str] = @py { return u }
extern emission[shell] fn run(c: Trusted[Str]) -> Int = @py { return 0 }
endorse[web] fn wash(x: Untrusted[Str]) -> Str {
  return endorse[web](x, reason="scrub")
}
service Ops { emission[shell, web] fn go(u: Str) -> Int }
component Agent provides ops: Ops {
  provide ops {
    fn go(u: Str) -> Int {
      let w = emit fetch(u)
      emit run(wash(w))
      return 1
    }
  }
}
'''


def _refusal(src: str, filename: str = "i.rvl") -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, filename)
    return excinfo.value


def test_body_minted_secret_through_mismatched_endorse_is_refused():
    err = _refusal(BODY_MINTED_SECRET)
    assert err.code == "G-SECRET-FLOW"
    assert "logit" in err.message


def test_body_minted_untrusted_through_mismatched_endorse_is_refused():
    err = _refusal(BODY_MINTED_UNTRUSTED)
    assert err.code == "G9"
    assert "run" in err.message


def test_no_endorse_control_is_refused_unchanged():
    err = _refusal(NO_ENDORSE)
    assert err.code == "G-SECRET-FLOW"
    assert "logit" in err.message


def test_matching_endorse_of_body_mint_still_compiles():
    compile_source(MATCHING_BODY_MINT, "matching-body.rvl")


def test_matching_endorse_of_argument_origin_still_compiles():
    compile_source(MATCHING_ARGUMENT, "matching-arg.rvl")

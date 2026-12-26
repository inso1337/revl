"""Issue #4464: an effect-acquired handle never carried its taint, so every
flow out of a `let h = effect <acquire> ...` binding read CLEAN and reached
sinks unchecked (G-SECRET-FLOW + G9 bypass).

Two gaps combined to hide the handle's taint:

* `_FlowChecker._stmt` had no `let-effect` arm, so the step fell to the
  generic child walk, which visited the acquire expression but discarded its
  result — the binding was never entered into the environment;
* a provide method reading an activation-body binding reads its own fresh
  env, and the variable-read path never consulted the component state world
  (`state_env`) that `_state_bindings` already classes an effect-acquired
  world as living in — so even a recorded binding read CLEAN inside a method.

The fix records the acquisition's taint on the binding (the children are
still walked exactly as the generic fallback walked them, so the `undo`
slot keeps its own sink checks) and lets a variable read of a state name
fall through to the state world when the local env does not carry it.

Checked here, on the py tier:

* the issue's repro — a `Secret[T]` handle acquired through an effect
  bracket and emitted to a `Trusted[T]` sink in the activation body — is
  refused with G-SECRET-FLOW, naming the sink;
* the same flow with the emit inside a provide method (the handle read
  across the activation/method boundary) is refused the same way;
* the G9 authority variant — an `Untrusted[T]` handle reaching a `Trusted[T]`
  shell sink — is refused with G9;
* the issue's control (the same flow through a plain method `let`) is
  refused identically before and after — no behaviour change there;
* a clean (unqualified) acquire used plainly still compiles — the common
  effect-bracket pattern is untouched.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import RevlError  # noqa: E402
from revl.compiler import compile_source  # noqa: E402

#: The issue's repro: a Secret[T] handle acquired through an effect bracket
#: and emitted to a Trusted[T] sink in the activation body. The site undo's
#: parameter declares Secret[T], so the teardown walk is legal and the emit
#: is the flow under test.
ACTIVATION_EMIT = '''\
type LogHandle = { id: Int }
extern acquire fn lease() -> Secret[LogHandle] undo release(result) = @py { return 7 }
extern pure fn release(h: Secret[LogHandle]) -> Unit = @py { return None }
extern emission[log] fn logit(h: Trusted[LogHandle]) -> Int = @py { return 0 }
service Ops { emission[log] fn go() -> Int }
component Agent provides ops: Ops {
  let tok = effect lease() undo release(tok)
  emit logit(tok)
  provide ops {
    fn go() -> Int { return 1 }
  }
}
'''

#: The same flow with the emit inside a provide method: the handle is read
#: across the activation/method boundary.
METHOD_EMIT = ACTIVATION_EMIT.replace(
    """  let tok = effect lease() undo release(tok)
  emit logit(tok)
  provide ops {
    fn go() -> Int { return 1 }
  }""",
    """  let tok = effect lease() undo release(tok)
  provide ops {
    fn go() -> Int {
      emit logit(tok)
      return 1
    }
  }""")

#: The G9 authority variant: an Untrusted[T] handle acquired through an
#: effect bracket reaching a Trusted[T] shell sink.
G9_VARIANT = '''\
type LogHandle = { id: Int }
extern acquire fn lease() -> Untrusted[LogHandle] undo release(result) = @py { return 7 }
extern pure fn release(h: Untrusted[LogHandle]) -> Unit = @py { return None }
extern emission[shell] fn run(h: Trusted[LogHandle]) -> Int = @py { return 0 }
service Ops { emission[shell] fn go() -> Int }
component Agent provides ops: Ops {
  let tok = effect lease() undo release(tok)
  emit run(tok)
  provide ops {
    fn go() -> Int { return 1 }
  }
}
'''

#: The issue's control: the same flow through a plain method `let`, refused
#: before and after this fix.
CONTROL_PLAIN_LET = '''\
type LogHandle = { id: Int }
extern pure fn lease() -> Secret[LogHandle] = @py { return 7 }
extern emission[log] fn logit(h: Trusted[LogHandle]) -> Int = @py { return 0 }
service Ops { emission[log] fn go() -> Int }
component Agent provides ops: Ops {
  provide ops {
    fn go() -> Int {
      let tok = lease()
      emit logit(tok)
      return 1
    }
  }
}
'''

#: A clean (unqualified) acquire used plainly — the common effect-bracket
#: pattern, which must keep compiling.
CLEAN_ACQUIRE = '''\
type LogHandle = { id: Int }
extern acquire fn lease() -> LogHandle undo release(result) = @py { return 7 }
extern pure fn release(h: LogHandle) -> Unit = @py { return None }
extern pure fn inspect(h: LogHandle) -> Int = @py { return 1 }
service Ops { fn go() -> Int }
component Agent provides ops: Ops {
  let tok = effect lease() undo release(tok)
  provide ops {
    fn go() -> Int {
      return inspect(tok)
    }
  }
}
'''


def _refusal(src: str, filename: str = "i.rvl") -> RevlError:
    with pytest.raises(RevlError) as excinfo:
        compile_source(src, filename)
    return excinfo.value


def test_activation_body_emit_of_the_acquired_handle_is_refused():
    err = _refusal(ACTIVATION_EMIT)
    assert err.code == "G-SECRET-FLOW"
    assert "logit" in err.message


def test_method_read_of_the_acquired_handle_is_refused():
    err = _refusal(METHOD_EMIT)
    assert err.code == "G-SECRET-FLOW"
    assert "logit" in err.message


def test_g9_authority_variant_is_refused():
    err = _refusal(G9_VARIANT)
    assert err.code == "G9"
    assert "run" in err.message


def test_control_plain_let_flow_is_refused_unchanged():
    err = _refusal(CONTROL_PLAIN_LET)
    assert err.code == "G-SECRET-FLOW"
    assert "logit" in err.message


def test_clean_acquire_still_compiles():
    compile_source(CLEAN_ACQUIRE, "clean.rvl")

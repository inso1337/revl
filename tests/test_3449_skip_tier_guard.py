"""issue #3449 fail-closed guard (PR #4241 review): the `skip` modifier on a
tier whose emitter does not implement it.

Thomas's order on PR #4241: a small refuse-on-unsupported-tier guard must land
BEFORE the PR merges, so no tier silently runs a skipped test body and counts
it as passed (docs/design/dx/1-test-and-assert.md #3449: "a skipped unit is
never counted as passed on any tier"). The py tier implements the modifier
(backends/python/emit.py `_emit_tests`, the shared `_RevlSkip` sentinel);
ts/rust/go/java/wasm do not yet; the doc-specified per-tier mechanisms
(ts `it.skip`/`ctx.skip`, rust `#[ignore]`, go `t.Skip`, java
`Assumptions.assumeFalse`, wasm `__revl_skip_<n>`) are the cross-tier port
follow-up; so each of those emitters now REFUSES a skip-carrying test by
name at emit time: its own `EmitError`, which the gate reports as
TIER_REFUSED (src/revl/gate.py `compile_to`) and the `revl test` runners
report as `[tier] fail: emitter refused: ...`. The wasm `lifecycle test`
driver never passes lifecycle units through the emitter (they are stripped
before emit), so it carries the same guard in src/revl/test.py
`_run_wasm_lifecycle`.

Everything here is toolchain-free: the refusal lives at emit/compile time, so
it is proven through the gate and the emitter modules, not through the
runners (whose toolchain preflights CI covers).
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from revl import compile_source  # noqa: E402
from revl import test as test_module  # noqa: E402
from revl.gate import TIER_REFUSED, TierRefusal, _emit_for_tier, compile_to  # noqa: E402

from _backend_import import backend_emitter  # noqa: E402

#: gate tier name -> backends/ directory name
TIER_DIRS = {
    "ts": "typescript",
    "rust": "rust",
    "go": "go",
    "java": "java",
    "wasm": "wasm",
}

GUARDED_TIERS = tuple(TIER_DIRS)

SKIP_DOC = 'test "needs a tool" skip "tool not installed" { assert 1 == 2 }\n'
COND_SKIP_DOC = ('test "root only" skip when 1 == 1 "root ignores file modes" '
                 '{ assert true }\n')
PLAIN_DOC = 'test "t" { assert true }\n'
TWO_SKIPS_DOC = ('test "a" skip "r1" { assert true }\n'
                 'test "b" skip when 1 == 2 "r2" { assert true }\n'
                 'test "c" { assert true }\n')

PAIR = """
service Store {
  fn get(key: Str) -> Str
  emission fn put(key: Str, value: Str) -> Int
}

component Kv provides kv: Store {
  config { size: Int = 16, label: Str }
  let m = effect Map.new() undo m.drop()
  provide kv {
    fn get(key) = m.get(key)
    fn put(key, value) {
      effect m.insert(key, value)
      undo   m.remove(key)
      return 1
    }
  }
}
"""

LIFECYCLE_SKIP_DOC = PAIR + """
lifecycle test "round trip" skip "needs a live host" {
  load Kv with { label: "x" }
  call kv.put("k", "v")
  unload Kv
  assert no_residue
}
"""

LIFECYCLE_PLAIN_DOC = PAIR + """
lifecycle test "round trip" {
  load Kv with { label: "x" }
  call kv.put("k", "v")
  unload Kv
  assert no_residue
}
"""


def _emitter(tier: str):
    return backend_emitter(TIER_DIRS[tier])


# ----------------------------------------------------------- the refusal itself

@pytest.mark.parametrize("tier", GUARDED_TIERS)
@pytest.mark.parametrize("doc, name, reason", [
    (SKIP_DOC, "needs a tool", "tool not installed"),
    (COND_SKIP_DOC, "root only", "root ignores file modes"),
], ids=["unconditional", "conditional"])
def test_a_skip_carrying_test_is_refused_with_tier_refused(tier, doc, name, reason):
    """The gate turns the emitter's named refusal into TIER_REFUSED, naming
    the tier, the test and the reason, never an emitted module with the
    modifier dropped."""
    emitted = compile_to(doc, tier)
    verdict = emitted.verdict
    assert not verdict.admitted
    assert verdict.code == TIER_REFUSED
    assert emitted.output is None
    assert f"the {tier} tier does not implement the skip modifier" in verdict.message
    assert name in verdict.message
    assert reason in verdict.message
    assert "#3449" in verdict.message


@pytest.mark.parametrize("tier", GUARDED_TIERS)
def test_the_emitter_raises_the_refusal_itself(tier):
    """Below the gate: `_emit_for_tier` carries the emitter's own `EmitError`
    out as `TierRefusal` (issue #1406), so every emitter consumer, not just
    `compile_to`, sees the refusal."""
    ir = compile_source(SKIP_DOC)
    with pytest.raises(TierRefusal) as info:
        _emit_for_tier(ir, tier)
    message = str(info.value)
    assert f"the {tier} tier does not implement the skip modifier" in message
    assert "tool not installed" in message


def test_the_refusal_names_every_skip_carrying_test():
    """One refusal lists every skip-carrying unit with its reason, so the
    author can drop them all in one pass."""
    emitted = compile_to(TWO_SKIPS_DOC, "rust")
    message = emitted.verdict.message
    assert emitted.verdict.code == TIER_REFUSED
    assert "test 'a' (reason: 'r1')" in message
    assert "test 'b' (reason: 'r2')" in message
    assert "'c'" not in message


@pytest.mark.parametrize("tier", GUARDED_TIERS)
def test_a_skip_carrying_lifecycle_test_is_refused(tier):
    """A `lifecycle test` takes the same modifier (lower.py attaches `skip`
    to lifecycle units too), so the guard covers it on every guarded tier."""
    emitted = compile_to(LIFECYCLE_SKIP_DOC, tier)
    verdict = emitted.verdict
    assert not verdict.admitted
    assert verdict.code == TIER_REFUSED
    assert f"the {tier} tier does not implement the skip modifier" in verdict.message
    assert "round trip" in verdict.message
    assert "needs a live host" in verdict.message


# ------------------------------------------------- the wasm lifecycle driver

def test_the_wasm_lifecycle_driver_refuses_a_skip_carrying_test():
    """The wasm runner strips lifecycle units before emit, so the emitter
    guard never sees them; the driver that builds their step scripts carries
    the same refusal, rendered like its siblings ("emitter refused: ...")."""
    ir = compile_source(LIFECYCLE_SKIP_DOC)
    (unit,) = ir["tests"]
    assert unit["skip"] == {"reason": "needs a live host"}
    verdict, detail = test_module._run_wasm_lifecycle(ir, [unit])
    assert verdict == "fail"
    assert detail.startswith("emitter refused: ")
    assert "the wasm tier does not implement the skip modifier" in detail
    assert "round trip" in detail
    assert "needs a live host" in detail


def test_the_wasm_lifecycle_driver_leaves_a_skip_free_test_alone():
    """Control: without the modifier the driver proceeds to its ordinary
    classify path; the guard adds nothing for skip-free units."""
    ir = compile_source(LIFECYCLE_PLAIN_DOC)
    (unit,) = ir["tests"]
    assert "skip" not in unit
    _verdict, detail = test_module._run_wasm_lifecycle(ir, [unit])
    assert "does not implement the skip modifier" not in str(detail)


# ------------------------------------------------------- byte-identical control

def _disable_guard(module, monkeypatch):
    """Neutralise the module's skip guard the way emit() invokes it: a direct
    global call on ts/rust/java/wasm, the `_DOCUMENT_REFUSALS` tuple on go."""
    if hasattr(module, "_DOCUMENT_REFUSALS"):
        monkeypatch.setattr(
            module, "_DOCUMENT_REFUSALS",
            tuple(f for f in module._DOCUMENT_REFUSALS
                  if f is not module._refuse_skip_tests))
    else:
        monkeypatch.setattr(module, "_refuse_skip_tests", lambda ir: None)


@pytest.mark.parametrize("tier", GUARDED_TIERS)
def test_skip_free_output_is_byte_identical(tier, monkeypatch):
    """The guard only ever raises; for a skip-free document it is inert, so
    the emitted output with the guard active is byte-identical to the output
    with the guard disabled."""
    module = _emitter(tier)
    ir = compile_source(PLAIN_DOC)
    assert module._refuse_skip_tests(ir) is None  # inert on skip-free IR
    with_guard = module.emit(ir)
    _disable_guard(module, monkeypatch)
    without_guard = module.emit(ir)
    assert with_guard == without_guard


# ------------------------------------------------------------- the py control

def test_the_py_tier_skip_path_is_unaffected():
    """py implements the modifier and carries no guard: a skip-carrying
    document still emits the sentinel raise, a skip-free one keeps no
    fingerprint of the feature at all (the head commit's byte-identity pin).
    """
    module = backend_emitter("python")
    assert not hasattr(module, "_refuse_skip_tests")

    emitted = compile_to(SKIP_DOC, "py")
    assert emitted.verdict.admitted
    assert "raise _revl_skip_sentinel(" in emitted.output
    assert "_RevlSkip as _revl_skip_sentinel" in emitted.output

    plain = compile_to(PLAIN_DOC, "py")
    assert plain.verdict.admitted
    assert "_RevlSkip" not in plain.output
    assert "_revl_skip_sentinel" not in plain.output


def test_the_guard_message_cannot_be_downgraded_to_a_skip_on_java():
    """src/revl/test.py `_lifecycle_refusal` downgrades an emit refusal to a
    skip verdict when the message carries both "lifecycle test" and "not
    lowerable" and the document has a lifecycle unit. The skip refusal must
    never match that sniff: it is a hard failure on every guarded tier."""
    ir = compile_source(LIFECYCLE_SKIP_DOC)
    with pytest.raises(TierRefusal) as info:
        _emit_for_tier(ir, "java")
    message = str(info.value)
    assert not test_module._lifecycle_refusal(ir, info.value)
    assert "not lowerable" not in message

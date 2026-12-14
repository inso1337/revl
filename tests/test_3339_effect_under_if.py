"""A provide method registers an `effect ... undo ...` under an `if` arm
(issue #3339, slice 1; docs/design/3339-registration-under-control-flow.md).

WHAT WAS WRONG. `effect m.insert(k, v) undo m.remove(k)` registered an inverse
at the method's top level only. Under `if` it was refused, so a method could not
write only when a condition held.

WHAT HOLDS NOW. A bracket (`effect`, `let x = effect ...`) registers where it
executes. An arm that runs registers its entry on the activation frame, in
execution order; an arm that does not run registers nothing. A loop body still
refuses it (slice 2), and so do `verified effect` and `await` under control
flow. The executed tests drive a live cordis-py composition; without the pinned
`cordis` fork they SKIP, and a skip is not a pass.
"""

from __future__ import annotations

import gc
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "tests", ROOT / "backends" / "python", ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from _backend_import import backend_emitter  # noqa: E402
from revl import RevlError, compile_source  # noqa: E402

needs_cordis = pytest.mark.skipif(
    importlib.util.find_spec("cordis") is None,
    reason="the records are cordis effects on a live composition; install "
           "the pinned fork with `sh backends/python/setup.sh`")

TIERS = ["python", "typescript", "go", "java", "rust"]

# the issue's `if` body, over `Str` keys (the host Map every tier carries)
IF_ONLY = """service Shelf { fn put(k: Str, v: Str) -> Str  fn get(k: Str) -> Str }
component Store provides sh: Shelf {
  let m = effect Map.new() undo m.drop()
  provide sh {
    fn put(k, v) {
      if (v.length() > 0) { effect m.insert(k, v) undo m.remove(k) }
      return v
    }
    fn get(k) = m.get(k) ?? ""
  }
}
"""

# both arms register, one nested arm, and a bound compare-and-set whose bind
# name is reused by the sibling arm
BOTH_ARMS = """service Shelf { fn put(k: Str, v: Str) -> Bool }
component Store provides sh: Shelf {
  let m = effect Map.new() undo m.drop()
  provide sh {
    fn put(k, v) {
      var won = false
      if (v.length() > 3) {
        if (k.length() > 0) {
          let ok = effect m.insert_if_absent(k, v) undo m.remove(k)
          won = ok
        }
      } else {
        let ok = effect m.insert_if_absent(k, "short") undo m.remove(k)
        won = !ok
      }
      return won
    }
  }
}
"""

LOOP = """service Shelf { fn put(k: Str) }
component Store provides sh: Shelf {
  let m = effect Map.new() undo m.drop()
  provide sh {
    fn put(k) {
      var n = 0
      %s
        effect m.insert(k, "x") undo m.remove(k)
        n += 1
      }
    }
  }
}
"""


def _text(out) -> str:
    return "\n".join(out.values()) if isinstance(out, dict) else out


def _steps(source: str):
    ir = compile_source(source, "t.rvl")
    return next(m for c in ir["components"] for s in c["body"]
                if s.get("step") == "provide" for m in s["methods"])["body"]


# ---------------------------------------------------------------------------
# frontend and every tier
# ---------------------------------------------------------------------------

def test_the_arm_carries_the_step_the_top_level_builds():
    arm = _steps(IF_ONLY)[0]["then"][0]
    top = _steps(IF_ONLY.replace(
        "if (v.length() > 0) { effect m.insert(k, v) undo m.remove(k) }",
        "effect m.insert(k, v) undo m.remove(k)"))[0]
    assert arm["step"] == "effect"
    arm.pop("line", None), top.pop("line", None)
    assert arm == top


def test_both_arms_and_a_nested_arm_lower():
    body = _steps(BOTH_ARMS)
    outer = next(s for s in body if s["step"] == "if")
    assert [s["step"] for s in outer["else"] if s["step"] == "let-effect"]
    inner = next(s for s in outer["then"] if s["step"] == "if")
    assert [s["step"] for s in inner["then"]][0] == "let-effect"
    # the sibling arms reuse the source name `ok` under distinct emitted names
    binds = {inner["then"][0]["bind"], outer["else"][0]["bind"]}
    assert len(binds) == 2


@pytest.mark.parametrize("backend", TIERS)
@pytest.mark.parametrize("source", [IF_ONLY, BOTH_ARMS], ids=["if", "both-arms"])
def test_every_hosted_tier_emits_the_registration_inside_the_branch(backend, source):
    out = _text(backend_emitter(backend).emit(compile_source(source, "t.rvl")))
    lines = out.splitlines()
    # the method's `return` is its last statement; the registration's inverse
    # sits before it and deeper than it, inside the branch, not hoisted out
    ret = max(i for i, ln in enumerate(lines)
              if ln.strip().startswith("return v") or ln.strip().startswith("return won"))
    depth = len(lines[ret]) - len(lines[ret].lstrip())
    window = lines[max(0, ret - 12):ret]
    for at, ln in enumerate(window):
        if "remove" not in ln.lower():
            continue
        deeper = len(ln) - len(ln.lstrip()) > depth
        closed_after = any(w.strip() in ("}", "} else {") for w in window[at + 1:])
        if deeper or closed_after:
            return
    pytest.fail("\n".join(lines[ret - 12:ret + 1]))


@pytest.mark.parametrize("tier", TIERS)
def test_every_hosted_tier_compiles_the_conditional_registration(tier):
    import validate  # noqa: PLC0415

    validator = validate.VALIDATORS[tier]
    reason = validator.unavailable()
    if reason:
        pytest.skip(f"{tier} toolchain unavailable: {reason}")
    for name, source in (("if", IF_ONLY), ("both", BOTH_ARMS)):
        out = backend_emitter(tier).emit(compile_source(source, "t.rvl"))
        (status, detail) = validator.check([(name, out)])[name]
        assert status == "ok", f"{tier} rejected {name}: {detail}"


def test_rust_registers_inside_the_branch_block():
    out = _text(backend_emitter("rust").emit(compile_source(IF_ONLY, "t.rvl")))
    # anchor on the arm's own `if`, then require the registration's label to
    # sit between its braces and before the method's `return`
    start = out.index("fn put(&self, k: String, v: String) -> String {")
    method = out[start:out.index("\n}\n", start)]
    head = method.index("if ")
    close = method.index("return v")
    arm = method[head:close]
    assert arm.rstrip().endswith("}")
    assert 'self.ctx.effect("Store.put.effect.0.then.0"' in arm


# ---------------------------------------------------------------------------
# what stays refused
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("head", ["while (n < 2) {", "for (x of [1, 2]) {"])
def test_a_loop_body_still_refuses_the_registration(head):
    with pytest.raises(RevlError) as ei:
        compile_source(LOOP % head, "t.rvl")
    text = str(ei.value)
    assert "inside a provide-method `while`/`for` body" in text
    assert "3339-registration-under-control-flow.md" in text


def test_a_loop_nested_in_an_arm_still_refuses_the_registration():
    src = LOOP % "if (k.length() > 0) { while (n < 2) {"
    src = src.replace("        n += 1\n      }\n    }", "        n += 1\n      } }\n    }")
    with pytest.raises(RevlError) as ei:
        compile_source(src, "t.rvl")
    assert "`while`/`for` body" in str(ei.value)


def test_a_verified_effect_under_if_is_refused():
    src = IF_ONLY.replace("if (v.length() > 0) { effect", "if (v.length() > 0) { verified effect")
    with pytest.raises(RevlError) as ei:
        compile_source(src, "t.rvl")
    assert "`verified effect` is not allowed inside a provide-method" in str(ei.value)


def test_the_arm_is_judged_by_the_inverse_rule_like_the_top_level():
    src = IF_ONLY.replace("undo m.remove(k) }\n      return v", "undo m.drop() }\n      return v")
    with pytest.raises(RevlError) as ei:
        compile_source(src, "t.rvl")
    assert ei.value.code == "G4"
    assert "must be its inverse" in str(ei.value)


RESTORE = """service Shelf { fn put(k: Str, v: Str) -> Str }
component Store provides sh: Shelf {
  let m = effect Map.new() undo m.drop()
  provide sh {
    fn put(k, v) {
      let was = m.get(k)
      %s
      effect m.insert(k, v)
        undo match was { Some(p) => m.insert(k, p), None => m.remove(k) }
      return v
    }
  }
}
"""


def test_a_restore_read_made_before_the_arm_is_the_value_the_arm_overwrote():
    src = (RESTORE % "").replace(
        "      effect m.insert(k, v)\n        undo match",
        "      if (v.length() > 0) {\n        effect m.insert(k, v)\n        undo match").replace(
        "None => m.remove(k) }\n      return", "None => m.remove(k) }\n      }\n      return")
    body = _steps(src)
    assert _find(body, "effect")["inverse"] == "table"


def _find(steps, kind):
    for s in steps:
        if s.get("step") == kind:
            return s
        for slot in ("then", "else", "body"):
            if isinstance(s.get(slot), list):
                found = _find(s[slot], kind)
                if found:
                    return found
    return None


def test_a_write_under_an_earlier_arm_breaks_a_later_restore_proof():
    # the read `was` is stale once an arm that may have run wrote the key
    src = RESTORE % ('if (v.length() > 3) {\n'
                     '        effect m.insert(k, "long") undo m.remove(k)\n'
                     '      }')
    with pytest.raises(RevlError) as ei:
        compile_source(src, "t.rvl")
    assert ei.value.code == "G4"
    assert "this table is written at this key between the read and the effect" in str(ei.value)


ELSE_IF = """service Shelf { fn put(k: Str, v: Str) -> Str }
component Store provides sh: Shelf {
  let m = effect Map.new() undo m.drop()
  provide sh {
    fn put(k, v) {
      if (v.length() > 5) {
        effect m.insert(k, "big") undo m.remove(k)
      } else if (v.length() > 2) {
        effect m.insert(k, "mid") undo m.remove(k)
      } else {
        return "none"
      }
      effect m.insert(k + "!", v) undo m.remove(k + "!")
      return v
    }
  }
}
"""


def test_an_else_if_chain_and_a_return_inside_an_arm_lower_and_register():
    body = _steps(ELSE_IF)
    first = body[0]
    assert first["step"] == "if"
    assert [s["step"] for s in first["then"]] == ["effect"]
    nested = first["else"][0]
    assert nested["step"] == "if" and [s["step"] for s in nested["then"]] == ["effect"]
    assert [s["step"] for s in nested["else"]] == ["return"]
    # the registration after the chain is still the method's own top-level step
    assert body[1]["step"] == "effect"


def test_a_restore_read_made_inside_the_same_arm_is_judged():
    src = """service Shelf { fn put(k: Str, v: Str) -> Str }
component Store provides sh: Shelf {
  let m = effect Map.new() undo m.drop()
  provide sh {
    fn put(k, v) {
      if (v.length() > 0) {
        let was = m.get(k)
        effect m.insert(k, v)
          undo match was { Some(p) => m.insert(k, p), None => m.remove(k) }
      }
      return v
    }
  }
}
"""
    assert _find(_steps(src), "effect")["inverse"] == "table"


def test_an_arm_may_name_a_handle_the_method_bound_before_it():
    # the ownership walk gives an arm the handles the enclosing body owns, so a
    # spawn bound before the `if` and named in an arm's bracket is judged as it
    # is at the top level, not as a borrow
    tpl = """service Work { fn run(n: Int) -> Int }
service Door { fn open(n: Int) -> Int }
component Worker provides w: Work { provide w { fn run(n) = n } }
component Host provides d: Door {
  provide d {
    fn open(n) {
      let s = effect spawn Worker undo s.dispose()
      %s
      return n
    }
  }
}
"""
    top = tpl % "effect s.dispose() undo s.dispose()"
    arm = tpl % "if (n > 0) { effect s.dispose() undo s.dispose() }"
    compile_source(top, "t.rvl")
    ir = compile_source(arm, "t.rvl")
    method = next(m for c in ir["components"] if c["name"] == "Host"
                  for s in c["body"] if s.get("step") == "provide"
                  for m in s["methods"])
    assert [s["step"] for s in method["body"][1]["then"]] == ["effect"]


def test_the_canary_sees_a_bracket_that_appears_under_an_arm():
    from revl.mcp import canary  # noqa: PLC0415

    base = IF_ONLY.replace(
        "if (v.length() > 0) { effect m.insert(k, v) undo m.remove(k) }", "")
    before = canary.slice_timeline(compile_source(base, "a.rvl"), "Store")
    after = canary.slice_timeline(compile_source(IF_ONLY, "b.rvl"), "Store")
    assert canary.compare_timelines(before, after)["diverged"] is True
    same = canary.slice_timeline(compile_source(IF_ONLY, "c.rvl"), "Store")
    assert canary.compare_timelines(after, same)["diverged"] is False


# ---------------------------------------------------------------------------
# the python runtime: an arm that runs registers, one that does not does not
# ---------------------------------------------------------------------------

def _session(source: str):
    from revl.mcp.session import Session  # noqa: PLC0415
    session = Session()
    session.load(compile_source(source, "t.rvl"))
    return session


def _effects() -> int:
    from cordis.fiber import FiberEffect  # noqa: PLC0415
    gc.collect()
    return sum(1 for o in gc.get_objects() if type(o) is FiberEffect)


@pytest.fixture
def drops(monkeypatch):
    """The data every host Map held when it was released."""
    seen: list = []
    runtime = sys.modules.get("runtime")
    if runtime is None:
        _session(IF_ONLY).unload()
        runtime = sys.modules["runtime"]
    original = runtime.Map.drop

    def drop(self):
        seen.append(dict(self.data))
        return original(self)

    monkeypatch.setattr(runtime.Map, "drop", drop)
    return seen


@needs_cordis
def test_an_untaken_arm_registers_nothing_and_a_taken_one_registers_once():
    session = _session(IF_ONLY)
    before = _effects()
    assert session.call("sh", "put", ["a", ""])["result"] == ""
    assert _effects() == before
    assert session.call("sh", "get", ["a"])["result"] == ""
    assert session.call("sh", "put", ["a", "5"])["result"] == "5"
    assert _effects() == before + 1
    assert session.call("sh", "get", ["a"])["result"] == "5"
    assert session.unload()["noResidue"] is True


@needs_cordis
def test_an_abort_removes_what_the_arm_wrote_and_leaves_no_residue(drops):
    session = _session(IF_ONLY)
    session.call("sh", "put", ["a", ""])
    session.call("sh", "put", ["b", "5"])
    session.call("sh", "put", ["c", "6"])
    report = session.abort()
    # the replay ran the two arm registrations; the untaken one had nothing
    assert drops == [{}]
    assert report.get("compensationResidue") in (None, [])


@needs_cordis
def test_two_taken_arms_are_replayed_in_reverse_order():
    from revl.mcp.session import Session  # noqa: PLC0415
    src = IF_ONLY
    session = Session()
    session.load(compile_source(src, "t.rvl"))
    runtime = sys.modules["runtime"]
    order: list = []
    original = runtime.Map.remove

    def remove(self, key):
        order.append(key)
        return original(self, key)

    runtime.Map.remove = remove
    try:
        session.call("sh", "put", ["a", "1"])
        session.call("sh", "put", ["skip", ""])
        session.call("sh", "put", ["b", "2"])
        session.call("sh", "put", ["c", "3"])
        session.abort()
    finally:
        runtime.Map.remove = original
    assert order == ["c", "b", "a"]


@needs_cordis
def test_the_bound_arms_register_on_the_branch_that_ran():
    session = _session(BOTH_ARMS)
    before = _effects()
    assert session.call("sh", "put", ["a", "long value"])["result"] is True
    assert _effects() == before + 1
    # the nested guard is false: nothing registers, nothing is won
    assert session.call("sh", "put", ["", "long value"])["result"] is False
    assert _effects() == before + 1
    # the else arm registers whichever way its compare-and-set went
    assert session.call("sh", "put", ["b", "x"])["result"] is False
    assert _effects() == before + 2
    assert session.call("sh", "put", ["b", "y"])["result"] is True
    assert _effects() == before + 3
    assert session.unload()["noResidue"] is True


@needs_cordis
def test_an_else_if_chain_registers_the_arm_that_ran_and_the_one_after_it():
    session = _session(ELSE_IF)
    before = _effects()
    assert session.call("sh", "put", ["a", "enormous"])["result"] == "enormous"
    assert _effects() == before + 2          # the big arm, then the tail effect
    assert session.call("sh", "put", ["b", "mid"])["result"] == "mid"
    assert _effects() == before + 4
    assert session.call("sh", "put", ["c", "x"])["result"] == "none"
    assert _effects() == before + 4          # returned from the arm: nothing
    assert session.unload()["noResidue"] is True

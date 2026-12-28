"""Issue #3340: one crossing gets one answer in a provide-method loop, whichever
way it is spelled.

Before, `emit ext(i)` in a `while`/`for` body was refused while
`let r = emit ext(i)` compiled and ran once per iteration, so an emission
declared `compensate` registered one compensation per iteration through the
spelling the refusal did not read. The rule now:

  * a BARE crossing (no site `compensate`, no extern-declared `compensate`)
    registers nothing, so it may be looped in both spellings;
  * a REGISTERING crossing (a site `compensate`, or a callee extern that
    declares one) is refused in both spellings until the teardown contract says
    what a registration per iteration means (#3339);
  * a module fn loop over such an extern is refused at the fn, where it would
    have dropped the compensation once per iteration (`emit many(n)`).
"""

from __future__ import annotations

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
    reason="drives a live cordis-py composition; install it with "
           "`sh backends/python/setup.sh`",
)

BACKENDS = ["python", "typescript", "go", "java", "rust", "wasm"]

_COMPENSATED = """
extern pure fn back(i: Int) = @py {{ return None }}
extern emission fn ext(i: Int) -> Int compensate back(0)
  = @py {{
    with open({sink!r}, 'a') as _f: _f.write('ext' + chr(10))
    return i + 100
  }}
"""

_BARE = """
extern emission fn ext(i: Int) -> Int
  = @py {{
    with open({sink!r}, 'a') as _f: _f.write('ext' + chr(10))
    return i + 100
  }}
"""

_COMPONENT = """
service Fill {{ emission fn fill(n: Int) -> Int }}
component Filler provides f: Fill {{
  provide f {{
    fn fill(n) {{
      var i = 0
      {body}
      return i
    }}
  }}
}}
"""

STATEMENT = "emit ext(i)"
VALUE = "let r = emit ext(i)"
SPELLINGS = [STATEMENT, VALUE]


def _body(loop: str, crossing: str) -> str:
    if loop == "top":
        return f"{crossing}\n      i = i + 1"
    if loop == "while":
        return f"while (i < n) {{ {crossing}\n        i = i + 1 }}"
    return f"for (k of [0, 1, 2]) {{ {crossing}\n        i = i + 1 }}"


def _source(extern: str, loop: str, crossing: str, sink: str = "/dev/null") -> str:
    return (extern.format(sink=sink)
            + _COMPONENT.format(body=_body(loop, crossing)))


def _compiles(source: str) -> bool:
    try:
        compile_source(source, "t.rvl")
    except RevlError:
        return False
    return True


# --- the checker: rows 3 and 4 of the issue get one answer ---------------------


@pytest.mark.parametrize("loop", ["while", "for"])
@pytest.mark.parametrize("crossing", SPELLINGS)
def test_a_bare_crossing_is_admitted_in_a_loop_in_both_spellings(loop, crossing):
    assert _compiles(_source(_BARE, loop, crossing))


@pytest.mark.parametrize("loop", ["while", "for"])
@pytest.mark.parametrize("crossing", SPELLINGS)
def test_a_compensated_crossing_is_refused_in_a_loop_in_both_spellings(loop, crossing):
    with pytest.raises(RevlError) as ei:
        compile_source(_source(_COMPENSATED, loop, crossing), "t.rvl")
    text = str(ei.value)
    assert "`ext`, which declares `compensate`" in text
    assert "inside a provide-method `while`/`for` body" in text
    assert "3339" in text


@pytest.mark.parametrize("crossing", SPELLINGS)
def test_the_controls_at_the_top_level_still_compile(crossing):
    assert _compiles(_source(_COMPENSATED, "top", crossing))
    assert _compiles(_source(_BARE, "top", crossing))


def test_both_spellings_get_the_same_refusal():
    def message(crossing):
        with pytest.raises(RevlError) as ei:
            compile_source(_source(_COMPENSATED, "while", crossing), "t.rvl")
        return str(ei.value).split(": ", 1)[1]

    assert message(STATEMENT) == message(VALUE)


def test_the_refusal_follows_the_extern_through_every_value_position():
    # `x = emit ...` reads the same crossing as the `let` spelling.
    for stmt in ("i = emit ext(i)", "let r = emit ext(i)\n        i = r"):
        assert not _compiles(_source(_COMPENSATED, "while", stmt))
        assert _compiles(_source(_BARE, "while", stmt))


def test_a_loop_nested_in_an_if_is_read_the_same_way():
    body = ("if (n > 0) {\n while (i < n) { let r = emit ext(i)\n"
            " i = i + 1 }\n }")
    assert not _compiles(_COMPENSATED.format(sink="/dev/null")
                         + _COMPONENT.format(body=body))
    assert _compiles(_BARE.format(sink="/dev/null") + _COMPONENT.format(body=body))


def test_a_site_compensate_is_refused_in_a_loop():
    src = """
service Bus { emission fn publish(topic: Str)  emission fn retract(topic: Str) }
service Sink { emission[bus] fn dump(lines: List[Str]) }
component C requires bus: Bus provides sink: Sink {
  provide sink {
    fn dump(lines) {
      for (line of lines) { emit bus.publish(line) compensate bus.retract(line) }
    }
  }
}
"""
    with pytest.raises(RevlError) as ei:
        compile_source(src, "t.rvl")
    assert "`emit ... compensate ...` step may not appear inside a provide-method" \
        in str(ei.value)


def test_a_service_crossing_is_admitted_in_a_loop_in_both_spellings():
    # the required-service route of the issue: the callee's own effects are the
    # callee's, so the caller's crossing is bare.
    tpl = """
service Log {{ emission fn write(line: Str) -> Int }}
service Sink {{ emission[log] fn dump(lines: List[Str]) -> Int }}
component C requires log: Log provides sink: Sink {{
  provide sink {{
    fn dump(lines) {{
      var n = 0
      for (line of lines) {{ {crossing}
        n = n + 1 }}
      return n
    }}
  }}
}}
"""
    for crossing in ("emit log.write(line)", "let r = emit log.write(line)"):
        assert _compiles(tpl.format(crossing=crossing))


def test_return_emit_in_a_loop_is_read_like_the_other_spellings():
    # `return emit ext(i)` exits the loop, but it is still the crossing the
    # loop would otherwise multiply, so it is refused like its siblings.
    body = "while (i < n) { return emit ext(i) }"
    assert not _compiles(_COMPENSATED.format(sink="/dev/null")
                         + _COMPONENT.format(body=body))
    assert _compiles(_BARE.format(sink="/dev/null")
                     + _COMPONENT.format(body=body))


def test_an_arrow_called_in_a_loop_crosses_once_per_call():
    # an arrow written inside the loop, and one written outside it and called
    # in it, are the same crossing per iteration.
    inside = "while (i < n) { let g = (x) => emit ext(x)\n let r = g(i)\n i = i + 1 }"
    outside = "let g = (x) => emit ext(x)\n      while (i < n) { let r = g(i)\n i = i + 1 }"
    once = "let g = (x) => emit ext(x)\n      let r = g(i)\n      i = i + 1"
    for body in (inside, outside):
        assert not _compiles(_COMPENSATED.format(sink="/dev/null")
                             + _COMPONENT.format(body=body))
        assert _compiles(_BARE.format(sink="/dev/null")
                         + _COMPONENT.format(body=body))
    # called once, outside any loop, it registers once: admitted as before
    assert _compiles(_COMPENSATED.format(sink="/dev/null")
                     + _COMPONENT.format(body=once))


def test_a_while_condition_is_a_looped_position_and_a_for_iterable_is_not():
    cond = "while (emit ext(i) < n) { i = i + 1 }"
    with pytest.raises(RevlError) as ei:
        compile_source(_COMPENSATED.format(sink="/dev/null")
                       + _COMPONENT.format(body=cond), "t.rvl")
    assert not str(ei.value).startswith("t.rvl:0:")
    assert "`ext`, which declares `compensate`" in str(ei.value)


def test_a_service_method_named_like_a_compensated_extern_is_not_refused():
    src = _COMPENSATED.format(sink="/dev/null") + """
service Log { emission fn ext(i: Int) -> Int }
service Fill { emission[log] fn fill(n: Int) -> Int }
component Filler requires log: Log provides f: Fill {
  provide f {
    fn fill(n) {
      var i = 0
      while (i < n) { emit log.ext(i)
        let r = emit log.ext(i)
        i = i + 1 }
      return i
    }
  }
}
"""
    assert _compiles(src)


# --- the module fn route: `emit many(n)` over a compensated extern --------------

_MANY = """
fn many(n: Int) -> Int {
  var i = 0
  var s = 0
  while (i < n) {
    s = s + ext(i)
    i = i + 1
  }
  return s
}
"""


@pytest.mark.parametrize("crossing", ["emit many(n)", "let r = emit many(n)"])
def test_a_fn_loop_over_a_compensated_extern_is_refused_at_the_fn(crossing):
    src = (_COMPENSATED.format(sink="/dev/null") + _MANY
           + _COMPONENT.format(body=_body("top", crossing)))
    with pytest.raises(RevlError) as ei:
        compile_source(src, "t.rvl")
    text = str(ei.value)
    assert "a call to `ext`, which declares `compensate`" in text
    assert "inside a fn or test `while`/`for` body" in text
    # anchored at the call, not at the whole program
    assert text.startswith("t.rvl:") and not text.startswith("t.rvl:0")


def test_a_fn_for_loop_and_a_while_condition_are_read_too():
    for_fn = """
fn many(xs: List[Int]) -> Int {
  var s = 0
  for (x of xs) { s = s + ext(x) }
  return s
}
"""
    cond_fn = """
fn many(n: Int) -> Int {
  var i = 0
  while (ext(i) < n) { i = i + 1 }
  return i
}
"""
    for fn in (for_fn, cond_fn):
        src = _COMPENSATED.format(sink="/dev/null") + fn
        with pytest.raises(RevlError):
            compile_source(src, "t.rvl")


def test_a_loop_in_a_test_body_is_read_too():
    src = (_COMPENSATED.format(sink="/dev/null")
           + 'test "loops" {\n'
             "  var i = 0\n  while (i < 3) { let r = ext(i)\n"
             "    i = i + 1 }\n}\n")
    with pytest.raises(RevlError) as ei:
        compile_source(src, "t.rvl")
    assert "inside a fn or test `while`/`for` body" in str(ei.value)


def test_a_fn_loop_over_a_bare_extern_is_admitted():
    src = (_BARE.format(sink="/dev/null") + _MANY
           + _COMPONENT.format(body=_body("top", "emit many(n)")))
    assert _compiles(src)


# --- every tier carries the admitted shape -------------------------------------

_LOOPED_DRAFT = """
service Log { emission fn write(line: Str) -> Int }
service Sink { emission[log] fn dump(lines: List[Str], n: Int) -> Int }
component C requires log: Log provides sink: Sink {
  provide sink {
    fn dump(lines, n) {
      var i = 0
      for (line of lines) {
        if (line.length() == 0) { continue }
        emit log.write(line)
        let r = emit log.write(`y`)
        if (i > n) { break }
        i = i + 1
      }
      while (i < n) {
        emit log.write(`x`)
        i = i + 1
      }
      return i
    }
  }
}
"""


def test_the_looped_crossing_lowers_to_the_emit_step_in_the_loop_body():
    ir = compile_source(_LOOPED_DRAFT)
    comp = next(c for c in ir["components"] if c["name"] == "C")
    provide = next(s for s in comp["body"] if s.get("step") == "provide")
    body = next(m for m in provide["methods"] if m["name"] == "dump")["body"]
    loop = next(s for s in body if s["step"] == "for")
    emits = [s for s in loop["body"] if s["step"] == "emit"]
    assert len(emits) == 1 and emits[0].get("compensate") is None
    nested = next(s for s in body if s["step"] == "while")
    assert [s["step"] for s in nested["body"]] == ["emit", "assign"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_every_tier_emits_the_looped_crossing(backend):
    out = backend_emitter(backend).emit(compile_source(_LOOPED_DRAFT))
    text = "\n".join(out.values()) if isinstance(out, dict) else out
    assert text.lower().count("write") >= 3


@pytest.mark.parametrize("tier", ["python", "typescript", "go", "java", "rust"])
def test_the_looped_crossing_compiles_on_tier(tier):
    import validate  # noqa: PLC0415

    validator = validate.VALIDATORS[tier]
    reason = validator.unavailable()
    if reason:
        pytest.skip(f"{tier} toolchain unavailable: {reason}")
    out = backend_emitter(tier).emit(compile_source(_LOOPED_DRAFT))
    status, detail = validator.check([("lc", out)])["lc"]
    assert status == "ok", f"{tier} rejected the emit: {detail}"


def test_wasm_looped_crossing_validates():
    import validate  # noqa: PLC0415

    validator = validate.VALIDATORS["wasm"]
    reason = validator.unavailable()
    if reason:
        pytest.skip(f"wasm toolchain unavailable: {reason}")
    out = backend_emitter("wasm").emit(compile_source(_LOOPED_DRAFT))
    status, detail = validator.check([("lc", out)])["lc"]
    assert status == "ok", f"wasm rejected the emit: {detail}"


# --- the runtime: one emission per iteration, nothing on the frame ---------------


def _steps_added(source: str, call_args: list):
    from revl.mcp.session import Session  # noqa: PLC0415

    ir = compile_source(source, "t.rvl")
    session = Session()
    session.load(ir, record=True)

    def kinds():
        counts: dict = {}
        for step in session.timeline("Filler")["steps"]:
            counts[step["kind"]] = counts.get(step["kind"], 0) + 1
        return counts

    before = kinds()
    result = session.call("f", "fill", call_args)
    after = kinds()
    added = {k: after[k] - before.get(k, 0) for k in after
             if after[k] != before.get(k, 0)}
    return result, added, session


@needs_cordis
@pytest.mark.parametrize("loop", ["while", "for"])
@pytest.mark.parametrize("crossing", SPELLINGS)
def test_each_iteration_records_one_emission_and_no_compensation(
        tmp_path, loop, crossing):
    sink = tmp_path / "sink.log"
    result, added, session = _steps_added(
        _source(_BARE, loop, crossing, str(sink)), [3])
    assert result["result"] == 3
    assert sink.read_text().splitlines() == ["ext"] * 3
    assert added == {"emission": 3}
    session.abort()


@needs_cordis
def test_break_and_continue_leave_the_frame_as_they_found_it(tmp_path):
    body = ("for (k of [0, 1, 2, 3, 4]) {\n"
            "        if (k == 1) { continue }\n"
            "        if (k == 3) { break }\n"
            "        emit ext(k)\n"
            "        i = i + 1 }")
    sink = tmp_path / "sink.log"
    src = (_BARE.format(sink=str(sink))
           + _COMPONENT.format(body=body))
    result, added, session = _steps_added(src, [0])
    # k = 0 and k = 2 cross; 1 is skipped, 3 leaves the loop
    assert result["result"] == 2
    assert sink.read_text().splitlines() == ["ext"] * 2
    assert added == {"emission": 2}
    session.abort()
    # an abort has no compensation to run: the loop registered none
    assert sink.read_text().splitlines() == ["ext"] * 2


@needs_cordis
@pytest.mark.parametrize("crossing", SPELLINGS)
def test_the_top_level_control_registers_one_compensation(tmp_path, crossing):
    # the contrast row: outside a loop the declared compensation registers
    # once, which is exactly what a looped crossing would have multiplied.
    sink = tmp_path / "sink.log"
    _, added, session = _steps_added(
        _source(_COMPENSATED, "top", crossing, str(sink)), [3])
    assert added == {"compensation": 1, "emission": 1}
    session.abort()

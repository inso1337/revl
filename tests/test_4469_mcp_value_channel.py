"""P4-007 (#4469): the MCP tool provenance had no value channel.

`_method_effects.walk_expr` read only `kind == "fn"` nodes, so a callable
referenced as a VALUE — `apply(shape, a)`, where `shape` is an `extern pure
fn` — was invisible to the provenance walk: the tool advertised
`openWorldHint: false` and `reachesHostCode: []` while the host body
genuinely runs at dispatch time. The direct-call control `shape(a)` reported
`openWorldHint: true`. The walk now also reads `var` nodes (module-level
names referenced as values; locals lower to `kind == "name"`), with the same
name-keyed lookup against `externs`/`reach` the `fn` arm already used, so a
value reference enumerates exactly what calling the same name by name would.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.mcp.schema import tools_from_ir  # noqa: E402


def _tool(source: str) -> dict:
    tools = {t["name"]: t for t in tools_from_ir(compile_source(source))}
    return tools["revl.s.op"]


def _effects(source: str) -> tuple:
    tool = _tool(source)
    return (tool["annotations"]["openWorldHint"],
            tool["x-revl"]["effects"]["reachesHostCode"])


VALUE_FORM = """
extern pure fn shape(x: Str) -> Str = @py { return x }
fn apply(f: (Str) -> Str, x: Str) -> Str { return f(x) }
service S {
  fn op(a: Str) -> Str
}
component C provides s: S {
  provide s {
    fn op(a) = apply(shape, a)
  }
}
"""

DIRECT_CALL = VALUE_FORM.replace("apply(shape, a)", "shape(a)")

PLAIN_FN_VALUE = """
extern pure fn shape(x: Str) -> Str = @py { return x }
fn middle(x: Str) -> Str { return shape(x) }
fn apply(f: (Str) -> Str, x: Str) -> Str { return f(x) }
service S {
  fn op(a: Str) -> Str
}
component C provides s: S {
  provide s {
    fn op(a) = apply(middle, a)
  }
}
"""

PLAIN_FN_DIRECT = PLAIN_FN_VALUE.replace("apply(middle, a)", "middle(a)")

NO_EXTERN = """
fn twice(x: Str) -> Str { return x + x }
service S {
  fn op(a: Str) -> Str
}
component C provides s: S {
  provide s {
    fn op(a) = twice(a)
  }
}
"""

EMISSION_DIRECT = """
extern emission fn ship(x: Str) -> Str = @py { return x }
service S {
  emission fn op(a: Str) -> Str
}
component C provides s: S {
  provide s {
    fn op(a) = emit ship(a)
  }
}
"""


def test_a_pure_extern_passed_as_a_value_is_enumerated():
    """The finding's reproducer: `apply(shape, a)` runs shape's host body at
    dispatch time, so the tool must not advertise a closed world."""
    assert _effects(VALUE_FORM) == (True, ["shape"])


def test_the_value_form_matches_the_direct_call_control():
    """`apply(shape, a)` and `shape(a)` run the same host body; their
    provenance must agree byte-for-byte on the host-code surface."""
    assert _effects(VALUE_FORM) == _effects(DIRECT_CALL)


def test_a_plain_fn_passed_as_a_value_mirrors_its_direct_call():
    """`middle` reaches the pure extern `shape` through its body; handed as a
    value it must enumerate the same host code as the direct call `middle(a)`,
    which the pre-existing `fn` arm already resolved through `reach`."""
    assert _effects(PLAIN_FN_VALUE) == (True, ["shape"])
    assert _effects(PLAIN_FN_VALUE) == _effects(PLAIN_FN_DIRECT)


def test_a_program_reaching_no_extern_stays_closed():
    assert _effects(NO_EXTERN) == (False, [])


def test_emission_annotations_are_unchanged():
    tool = _tool(EMISSION_DIRECT)
    assert tool["annotations"]["openWorldHint"] is True
    assert tool["annotations"]["readOnlyHint"] is False
    assert tool["annotations"]["destructiveHint"] is True
    assert tool["x-revl"]["effects"]["reachesHostCode"] == ["ship"]

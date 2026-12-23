"""Issue #4060: a field read off an applied generic record is typed.

`let x: Box[Int] = { ... }` left `x.v + x.n` without the `operands` annotation:
the declared-type table is keyed by the record's head, `Box[Int]` missed it, and
the field read answered "unknown". Every backend then rendered its host operator,
so the sum wrapped (go, java) or grew past 64 bits (python, typescript) where the
same sum over an inferred local trapped. The read now resolves at the
instantiation, in both type oracles (`infer_ast` for a `fn` body, `infer_ir` for
a component body) and in the self-host twin.
"""

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_source  # noqa: E402
from revl.errors import RevlError  # noqa: E402
from revl.placement import backend_emit_module  # noqa: E402
from revl.test import RUNNERS  # noqa: E402
from test_selfhost_lower_ir import _exec_emitted  # noqa: E402

TYPES = """
type Box[T] = { v: T, n: Int }
type Bag[T] = { xs: List[T], o: Opt[T], n: Int }
type Two[A, B] = { a: A, b: B }
type Cb[T] = { f: (T) -> T, n: Int }
"""

# name -> (declaration, the `operands` of the returned expression)
READS = {
    "typed let": ("""fn f() -> Int {
  let x: Box[Int] = { v: 1, n: 1 }
  return x.v + x.n
}""", "Int"),
    "typed var": ("""fn f() -> Int {
  var x: Box[Int] = { v: 1, n: 1 }
  return x.v * x.n
}""", "Int"),
    "parameter": ("fn f(x: Box[Int]) -> Int { return x.v - x.n }", "Int"),
    "negation": ("fn f(x: Box[Int]) -> Int { return -x.v }", "Int"),
    "nested": ("fn f(x: Box[Box[Int]]) -> Int { return x.v.v + x.v.n }", "Int"),
    "a List[T] field": ("fn f(x: Bag[Int]) -> Int { return x.xs[0] + x.n }", "Int"),
    "an Opt[T] field": ("fn f(x: Bag[Int]) -> Int { return (x.o ?? 1) + x.n }", "Int"),
    "an Opt argument": (
        "fn f(x: Box[Opt[Int]]) -> Int { return (x.v ?? 1) + x.n }", "Int"),
    "through a local": ("""fn f(x: Box[Int]) -> Int {
  let y = x.v
  return y + 1
}""", "Int"),
    "the second parameter": (
        "fn f(x: Two[Float, Int]) -> Int { return x.b + x.b }", "Int"),
    "beside a function-typed field": (
        "fn f(x: Cb[Int]) -> Int { return x.n + x.n }", "Int"),
    "Int32": ("fn f(x: Box[Int32]) -> Int32 { return x.v + x.v }", "Int32"),
    "Float is not integer arithmetic": (
        "fn f(x: Box[Float]) -> Float { return x.v + x.v }", "Float"),
    "Str order": ("fn f(x: Box[Str]) -> Bool { return x.v < x.v }", "Str"),
    "a concrete field with T open": (
        "fn f[T](x: Box[T]) -> Int { return x.n + x.n }", "Int"),
    "a T field with T open": (
        "fn f[T](x: Box[T], y: T) -> Bool { return x.v == y }", None),
}

METHOD = TYPES + """
service S { fn m(x: Box[Int]) -> Int }
component C provides s: S {
  provide s { fn m(x) = x.v + x.n }
}
"""


@pytest.fixture(scope="module")
def lower_to_ir():
    return _exec_emitted()["lower_to_ir"]


@pytest.mark.parametrize("name", sorted(READS))
def test_field_read_carries_the_instantiated_type(lower_to_ir, name: str):
    body, operands = READS[name]
    source = TYPES + body + "\n"
    reference = compile_source(source)["functions"]
    assert reference[0]["body"][-1]["expr"].get("operands") == operands
    assert json.loads(lower_to_ir(source))["functions"] == reference


def test_method_body_field_read_carries_the_instantiated_type(lower_to_ir):
    reference = compile_source(METHOD)["components"]
    assert '"operands": "Int"' in json.dumps(reference)
    assert json.loads(lower_to_ir(METHOD))["components"] == reference


@pytest.mark.parametrize("body, needle", [
    ("fn f(x: Box[Int]) -> Str { return x.v }", "expects `Str`, got `Int`"),
    ("fn f(x: Box[Int32]) -> Int { return x.v + x.n }",
     "does not mix `Int32` and `Int`"),
    # an open `T` is not a number, whether it is a parameter or a field
    ("fn f[T](x: Box[T], y: Int) -> Int { return x.v + y }", "got `T`"),
])
def test_known_field_type_meets_the_existing_checks(body: str, needle: str):
    with pytest.raises(RevlError) as info:
        compile_source(TYPES + body + "\n")
    assert needle in str(info.value)


def _program(v: str) -> str:
    return f"""type Box[T] = {{ v: T, n: Int }}
fn f() -> Int {{
  let x: Box[Int] = {{ v: {v}, n: 1 }}
  return x.v + x.n
}}
test "t" {{ assert f() != 0 }}
"""


# Tiers whose emitted struct for a generic record does not compile. The skip
# lifts itself once the control program passes; until then the emitted text is
# asserted by `test_emitted_sum_is_checked`.
UNBUILT = {
    "go": "go does not build a generic record yet (issue #3847)",
    "rust": "rust does not build a generic record yet",
}


def _traps(tier: str) -> None:
    # The control has the same shape and stays in range, so a tier that cannot
    # build the program at all is told apart from one that traps.
    status, message = RUNNERS[tier](compile_source(_program("1")))
    if status == "skip":
        pytest.skip(f"{tier}: {message}")
    if tier in UNBUILT and status != "pass":
        pytest.skip(UNBUILT[tier])
    assert status == "pass", f"{tier}: {message}"
    status, message = RUNNERS[tier](
        compile_source(_program("9223372036854775807")))
    assert status == "fail", f"{tier} did not trap on Int overflow: {message}"


@pytest.mark.parametrize("tier", ("py", "ts", "go"))
def test_overflow_traps(tier: str):
    _traps(tier)


@pytest.mark.skipif(not os.environ.get("REVL_CROSS_TIER_SLOW"),
                    reason="set REVL_CROSS_TIER_SLOW=1 (cargo/javac are slow)")
@pytest.mark.parametrize("tier", ("rust", "java"))
def test_overflow_traps_slow(tier: str):
    _traps(tier)


@pytest.mark.parametrize("backend, checked", [
    ("go", "revlAdd(x.V, x.N)"),
    ("java", "revlAdd(x.v, x.n)"),
    ("rust", "(x.v).checked_add(x.n)"),
])
def test_emitted_sum_is_checked(backend: str, checked: str):
    emitted = backend_emit_module(backend).emit(compile_source(_program("1")))
    text = "\n".join(emitted.values()) if isinstance(emitted, dict) else emitted
    assert checked in text

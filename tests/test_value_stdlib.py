"""The stdlib VALUE module (roadmap item 180, docs/stdlib-value.md,
stdlib/value.rvl).

`Value` is the erased-dynamic type: the runtime union of record / list /
scalar / null. It is the NAMED, reusable generalisation of the `Any` boundary
stdlib/json.rvl documents — and the fundamental Path B enabler surfaced by
item 174: a self-hosted emitter walking a `kind`-discriminated IR document had
to bridge every access through private `@py` accessors
(`g`/`gs`/`alist`/`at`/`child_nodes`/…, as selfhost/emit_py.rvl did) because
the checker refuses stdlib methods on an unpinned `Any` receiver (G8). This
module is that bridge, once and typed, so the walk is PURE revl.

Checked here:
  * the module imports through `use` and its externs reach the IR;
  * checker support: a concrete Str/Int/List/record flows INTO a `Value`
    argument, and a `Value` flows OUT into any typed position — the
    compatibility rule that replaces the G8 refusal;
  * the py tier EXECUTES a pure-revl navigation of a real IR document using
    ONLY these accessors (no `@py`), producing the right result;
  * TOTALITY: every accessor returns a typed default / `Opt` `None` on a shape
    mismatch and never crashes.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files  # noqa: E402
from revl.test import run_py, run_ts  # noqa: E402

STDLIB = ROOT / "stdlib" / "value.rvl"

#: a self-hosted-emitter-shaped consumer: navigate a kind-discriminated IR
#: document (records / lists / scalars) using ONLY the Value accessors — the
#: proof that the `@py` bridge selfhost/emit_py.rvl carries is no longer needed.
CONSUMER = """\
use "stdlib/value.rvl" {
  value_kind, value_is_null, value_field, value_opt, value_has, value_has_key,
  value_list, value_at, value_children, value_len,
  value_str, value_int, value_bool, value_keys
}

// Render a `kind`-discriminated expression IR back to source — the shape a
// self-hosted emitter walks, in PURE revl (no @py accessors of its own).
fn render(node: Value) -> Str {
  let k = value_str(value_field(node, "kind"))
  if (k == "bin") {
    let l = render(value_field(node, "left"))
    let r = render(value_field(node, "right"))
    return `(${l} ${value_str(value_field(node, "op"))} ${r})`
  }
  if (k == "lit") { return value_str(value_field(node, "text")) }
  if (k == "list") {
    var parts = []
    for (c of value_list(value_field(node, "items"))) { parts = parts.push(render(c)) }
    return `[${parts.join(", ")}]`
  }
  return "?"
}

// A whole-document leaf count through the generic children driver — the walk
// terminates at scalar leaves exactly as `child_nodes` recursion does.
fn leaf_count(node: Value) -> Int {
  let cs = value_children(node)
  if (cs.length() == 0) { return 1 }
  var n = 0
  for (c of cs) { n = n + leaf_count(c) }
  return n
}

// Opt access distinguishes an absent field from a present one.
fn op_or_none(node: Value) -> Str {
  return match value_opt(node, "op") {
    Some(x) => value_str(x),
    None => "<none>",
  }
}

fn has_op(node: Value) -> Bool { return value_has(node, "op") }

// Key PRESENCE regardless of value (#3819): true for a present-null field.
fn has_key_op(node: Value) -> Bool { return value_has_key(node, "op") }

fn item_at(node: Value, i: Int) -> Str {
  return value_str(value_field(value_at(value_field(node, "items"), i), "text"))
}

// ---- key enumeration (item 188): walk a keyed record in PURE revl ----------
// A `services`-shaped doc: enumerate its service names in insertion order.
fn service_names(comp: Value) -> List[Str] {
  return value_keys(value_field(comp, "services"))
}

// value_keys + value_field IS the entries pattern: join "name=<kind>" per key,
// in insertion order, using only the accessors (no @py of its own).
fn service_kinds(comp: Value) -> Str {
  var parts = []
  for (k of value_keys(value_field(comp, "services"))) {
    let svc = value_field(value_field(comp, "services"), k)
    parts = parts.push(`${k}=${value_str(value_field(svc, "kind"))}`)
  }
  return parts.join(",")
}

// ---- totality: value_keys of a non-record is empty, never crashes ----------
fn t_keys_of_scalar_empty() -> Int { return value_keys(node_of_int()).length() }
fn t_keys_of_list_empty() -> Int { return value_keys([1, 2, 3]).length() }
fn t_keys_of_null_empty() -> Int { return value_keys(value_field("s", "k")).length() }

// ---- totality: every mismatch returns a typed default, never crashes -------
fn t_str_of_missing() -> Str { return value_str(value_field("scalar", "nope")) }
fn t_int_of_record() -> Int { return value_int(value_field(node_of_int(), "x")) }
fn t_kind_of_null() -> Str { return value_kind(value_field(node_of_int(), "absent")) }
fn t_len_of_scalar() -> Int { return value_len(node_of_int()) }
fn t_at_out_of_range() -> Bool { return value_is_null(value_at(empty_list(), 9)) }
fn t_bool_of_str() -> Bool { return value_bool(value_field("s", "k")) }
fn t_list_of_scalar_empty() -> Int { return value_list(node_of_int()).length() }

fn node_of_int() -> Value { return value_field("x", "y") }   // a null Value
fn empty_list() -> Value { return value_field("x", "y") }
"""


@pytest.fixture(scope="module")
def consumer_ir(tmp_path_factory):
    # the module resolves relative to the importing file, so the stdlib file
    # sits beside the consumer fixture (its repo content is pinned by
    # test_module_file_is_the_documented_surface)
    d = tmp_path_factory.mktemp("value_consumer")
    (d / "stdlib").mkdir()
    (d / "stdlib" / "value.rvl").write_text(STDLIB.read_text(encoding="utf-8"),
                                            encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(CONSUMER, encoding="utf-8")
    return compile_files([str(main)])


# a small kind-discriminated IR document: bin(+, lit 1, list[lit 2, lit 3])
DOC = {
    "kind": "bin", "op": "+",
    "left": {"kind": "lit", "text": "1"},
    "right": {"kind": "list", "items": [
        {"kind": "lit", "text": "2"},
        {"kind": "lit", "text": "3"},
    ]},
}


# ---------------------------------------------------------------- the module

def test_module_imports_and_externs_reach_the_ir(consumer_ir):
    names = {e["name"]: e for e in consumer_ir["externs"]}
    expected = {
        "value_kind", "value_is_null", "value_field", "value_opt", "value_has",
        "value_has_key",
        "value_list", "value_at", "value_children", "value_len",
        "value_str", "value_int", "value_float", "value_bool", "value_keys",
    }
    assert set(names) == expected
    assert names["value_kind"]["returns"] == "Str"
    assert names["value_field"]["returns"] == "Value"
    assert names["value_list"]["returns"] == "List[Value]"
    assert names["value_opt"]["returns"] == "Opt[Value]"
    assert names["value_keys"]["returns"] == "List[Str]"
    assert names["value_float"]["returns"] == "Float"
    # py, ts, and rs are all shipped now: item 368 made the module two-tier (py +
    # ts, the wire tiers), and item 391 / #106 added the rs tier — every accessor
    # walks a `serde_json::Value` boxed in `cordis::Value` (as stdlib/json.rvl
    # boxes) so a self-hosted emitter reads a json_parse'd backend-IR document in
    # pure revl when COMPILED TO RUST (native `compile_to`, #98 Stage 4). go and
    # java carry bodies too (#3143); wasm stays the documented follow-up
    # (docs/stdlib-value.md).
    for e in consumer_ir["externs"]:
        assert set(e["bodies"]) == {"py", "ts", "rs", "go", "java"}, e["name"]
    assert consumer_ir["ir_version"] == 3


def test_module_file_is_the_documented_surface():
    text = STDLIB.read_text(encoding="utf-8")
    assert "pub extern pure fn value_kind(v: Value) -> Str" in text
    assert "pub extern pure fn value_field(v: Value, name: Str) -> Value" in text
    assert "pub extern pure fn value_has_key(v: Value, name: Str) -> Bool" in text
    assert "pub extern pure fn value_list(v: Value) -> List[Value]" in text
    assert "pub extern pure fn value_keys(v: Value) -> List[Str]" in text


def test_value_is_a_reserved_builtin_type(tmp_path):
    # the checker reserves `Value` (typecheck._BUILTIN_TYPE_NAMES), so an
    # explicit `[Value]` type parameter may not shadow it
    from revl.errors import RevlError
    p = tmp_path / "m.rvl"
    p.write_text("fn id[Value](x: Value) -> Value { return x }\n",
                 encoding="utf-8")
    with pytest.raises(RevlError, match="shadows a builtin type"):
        compile_files([str(p)])


# ---------------------------------------------------------------- py tier

def _exec_python(ir: dict):
    spec = importlib.util.spec_from_file_location(
        "pyemit_value", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "value.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


def test_py_tier_navigates_ir_in_pure_revl(consumer_ir):
    ns = _exec_python(consumer_ir)
    # the PROOF: a pure-revl walk of a records/lists/scalars document, no @py
    assert ns["render"](DOC) == "(1 + [2, 3])"
    assert ns["item_at"](DOC["right"], 0) == "2"
    assert ns["item_at"](DOC["right"], 1) == "3"


def test_py_tier_children_driver_reaches_every_leaf(consumer_ir):
    ns = _exec_python(consumer_ir)
    # leaves: 'bin' + '+' + (lit: 'lit','1') + (list: 'list' + two lits x2) = 9
    assert ns["leaf_count"](DOC) == 9
    assert ns["leaf_count"]({"kind": "lit", "text": "x"}) == 2  # 'lit','x'
    assert ns["leaf_count"]("scalar") == 1


def test_py_tier_opt_distinguishes_absent_from_present(consumer_ir):
    ns = _exec_python(consumer_ir)
    assert ns["op_or_none"](DOC) == "+"
    assert ns["op_or_none"]({"kind": "lit", "text": "1"}) == "<none>"
    assert ns["has_op"](DOC) is True
    assert ns["has_op"]({"kind": "lit"}) is False
    # #3819: key PRESENCE is independent of the value — a present-null field
    # is a carried key even though `value_has` reads it back false
    assert ns["has_key_op"]({"op": None}) is True
    assert ns["has_key_op"]({"kind": "lit"}) is False
    assert ns["has_key_op"]("scalar") is False


def test_py_tier_accessors_are_total(consumer_ir):
    ns = _exec_python(consumer_ir)
    # every mismatch returns a typed default, never raises
    assert ns["t_str_of_missing"]() == ""
    assert ns["t_int_of_record"]() == 0
    assert ns["t_kind_of_null"]() == "null"
    assert ns["t_len_of_scalar"]() == 0
    assert ns["t_at_out_of_range"]() is True
    assert ns["t_bool_of_str"]() is False
    assert ns["t_list_of_scalar_empty"]() == 0


# ------------------------------------------------- kind lookup by exact type (2903)

def _chain_kind(v):
    """The pre-2903 isinstance chain, verbatim: the oracle the lookup must match."""
    if isinstance(v, dict): return "record"
    if isinstance(v, (list, tuple)): return "list"
    if isinstance(v, bool): return "bool"
    if isinstance(v, int): return "int"
    if isinstance(v, float): return "float"
    if isinstance(v, str): return "str"
    return "null"


def _kind_samples():
    import collections
    import enum

    class D(dict): pass
    class L(list): pass
    class S(str): pass
    class I(int): pass
    class F(float): pass
    class E(enum.IntEnum):
        A = 1

    return [
        {}, {"a": 1}, {"a": {"b": [1, {"c": None}]}}, D(a=1),
        collections.OrderedDict(a=1),
        [], [1, "x", None], [[1], [[2.5]], {"k": []}], L([1]), (), (1, 2),
        True, False, 0, 1, -7, 2 ** 70, 0.0, 1.5, float("inf"), float("nan"),
        "", "x", S("x"), I(3), F(2.5), E.A,
        None, b"bytes", object(), len, 1 + 2j,
    ]


def test_py_value_kind_agrees_with_the_isinstance_chain(consumer_ir):
    ns = _exec_python(consumer_ir)
    for v in _kind_samples():
        assert ns["value_kind"](v) == _chain_kind(v), repr(v)
    # the five scalar kinds, bool kept apart from the int it subclasses
    assert [ns["value_kind"](x) for x in (True, 1, 1.5, "s", None)] == [
        "bool", "int", "float", "str", "null"]
    assert ns["value_kind"]([{"a": [None]}]) == "list"
    assert ns["value_kind"]({"a": [None]}) == "record"


def test_py_value_kind_probes_an_exact_type_table_first(consumer_ir):
    ns = _exec_python(consumer_ir)
    assert "_revl_value_kind_by_type" not in ns
    ns["value_kind"](1)
    table = ns["_revl_value_kind_by_type"]
    assert table[bool] == "bool" and table[int] == "int"
    assert table[type(None)] == "null" and table[tuple] == "list"
    # a subclass is not in the table, so it still takes the isinstance fallback
    class D(dict): pass
    assert D not in table and ns["value_kind"](D()) == "record"


def test_py_value_kind_survives_a_user_type_named_nameerror(tmp_path):
    # a user `type NameError` is emitted as `class NameError`, shadowing the
    # builtin; the first value_kind call must not depend on catching it
    d = tmp_path / "shadow"
    (d / "stdlib").mkdir(parents=True)
    (d / "stdlib" / "value.rvl").write_text(
        STDLIB.read_text(encoding="utf-8"), encoding="utf-8")
    (d / "main.rvl").write_text(
        'use "stdlib/value.rvl" { value_kind }\n'
        "type NameError = { code: Int }\n"
        "fn t_kind_of_null() -> Str { return value_kind(value_field_null()) }\n"
        "fn value_field_null() -> Value { return value_kind_probe() }\n"
        "extern pure fn value_kind_probe() -> Value = @py { return None }\n",
        encoding="utf-8")
    ns = _exec_python(compile_files([str(d / "main.rvl")]))
    assert "NameError" in ns and isinstance(ns["NameError"], type)
    assert not issubclass(ns["NameError"], BaseException)
    assert ns["t_kind_of_null"]() == "null"
    assert ns["value_kind"]({"a": 1}) == "record"


# ---------------------------------------------------------- key enumeration (188)

# a component doc whose `services` record is keyed by name — the exact shape a
# self-hosted emitter walks to build the SERVICES table / `inject` list. The
# insertion order below (logger, db, cache) is the contract value_keys must
# preserve, deliberately NOT alphabetical so a stray sort would be caught.
COMP = {
    "services": {
        "logger": {"kind": "Logger"},
        "db": {"kind": "Db"},
        "cache": {"kind": "Cache"},
    },
    "order": [1, 2, 3],
}


def test_py_tier_value_keys_are_in_insertion_order(consumer_ir):
    ns = _exec_python(consumer_ir)
    # the KEY-enumeration proof: names come back in insertion order, not sorted
    assert ns["service_names"](COMP) == ["logger", "db", "cache"]
    # value_keys + value_field is the entries pattern, walked in PURE revl
    assert ns["service_kinds"](COMP) == "logger=Logger,db=Db,cache=Cache"


def test_py_tier_value_keys_is_total(consumer_ir):
    ns = _exec_python(consumer_ir)
    # a non-record receiver (scalar, list, null) yields [] — never crashes
    assert ns["t_keys_of_scalar_empty"]() == 0
    assert ns["t_keys_of_list_empty"]() == 0
    assert ns["t_keys_of_null_empty"]() == 0


# --------------------------------------- inherited-key read regression (ts)

def test_ts_readers_consult_own_keys_only():
    """`value_field` / `value_opt` / `value_has` / `value_has_key` must read OWN
    keys only on the ts tier — `Object.prototype.hasOwnProperty.call(v, name)`,
    never a bare `name in v` or a direct `v[name]`. The `in` operator (and an
    unguarded read) walks the prototype chain, so `constructor` / `toString` /
    `__proto__` would read back as members a parsed JSON object never carried,
    diverging from the py `dict.get`. Sibling of the json_parse `__proto__`
    finding (#319).

    Pinned at the source level so node is not required; the read model is the
    py `dict.get`, already exercised by the py-tier suites above."""
    ir = compile_files([str(STDLIB)])
    bodies = {e["name"]: e["bodies"]["ts"] for e in ir["externs"]}
    for name in ("value_field", "value_opt", "value_has", "value_has_key"):
        ts = bodies[name]
        assert "hasOwnProperty" in ts, \
            f"{name} @ts must read own keys only (hasOwnProperty), not the " \
            "prototype chain"
        # the prototype-walking membership test must not be how a field is found
        # (the old `value_field` guard `&& (name in v)`); backtick prose in the
        # body comments is not this operative form.
        assert "(name in v)" not in ts, \
            f"{name} @ts must not use the prototype-walking `(name in v)`"


# ------------------------------------- code-point length regression (ts unit)

# A revl `Str` counts CODE POINTS on every tier (docs/strings.md §"Why code
# points, and not the JS-prior UTF-16"), and the ts backend already rewrites the
# Str methods that way (`revlCps`/`revlLen`, item 435). A hand-written `@ts`
# extern body that reaches for the host's own `s.length` re-introduces the JS
# unit instead: `value_len` answered 2 for the single scalar U+1F600 on ts where
# py `len` and rs `chars().count()` answered 1 — one source with two meanings,
# the divergence `syntax-2.0 §0` and docs/strings.md forbid, and a
# tier-divergent answer to a length a policy check or a bound may size against.
#
# U+1F600 is reached through `json_parse` so the source stays ASCII.
CODEPOINT_CONSUMER = """\
use "stdlib/json.rvl" { json_parse }
use "stdlib/value.rvl" { value_len }

pub fn astral_len() -> Int { return value_len(json_parse("\\"\\\\ud83d\\\\ude00\\"")) }
pub fn padded_len() -> Int { return value_len(json_parse("\\"x\\\\ud83d\\\\ude00y\\"")) }
pub fn bmp_len() -> Int { return value_len(json_parse("\\"\\\\u00e9\\"")) }

test "value_len counts code points, not UTF-16 units" {
  assert astral_len() == 1
  assert padded_len() == 3
  assert bmp_len() == 1
}
"""


@pytest.fixture(scope="module")
def codepoint_ir(tmp_path_factory):
    # value.rvl (the accessor under test) + json.rvl (the only pure-revl way to
    # build a non-BMP scalar) beside the consumer, as a real `use` resolves them
    d = tmp_path_factory.mktemp("value_codepoint")
    (d / "stdlib").mkdir()
    for name in ("value.rvl", "json.rvl"):
        (d / "stdlib" / name).write_text(
            (ROOT / "stdlib" / name).read_text(encoding="utf-8"),
            encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(CODEPOINT_CONSUMER, encoding="utf-8")
    return compile_files([str(main)])


def test_value_len_ts_body_decodes_a_str_before_counting():
    """The `@ts` string branch must DECODE before it counts, so a `Str` and a
    list cannot share one `v.length`. Pinned at the source level so node is not
    required; the value itself is proven by the tier tests below."""
    ir = compile_files([str(STDLIB)])
    ts = {e["name"]: e["bodies"]["ts"] for e in ir["externs"]}["value_len"]
    assert "Array.from(v).length" in ts, \
        "value_len @ts must count a Str's code points (Array.from), not the " \
        "host's UTF-16 code units"
    assert 'typeof v === "string" || Array.isArray(v)' not in ts, \
        "value_len @ts must not share one `v.length` between a Str and a list"


def test_py_tier_value_len_counts_code_points(codepoint_ir):
    verdict, detail = run_py(codepoint_ir)
    assert verdict == "pass", detail


def test_ts_tier_value_len_counts_code_points(codepoint_ir):
    # the same assertions under vitest when the toolchain is present; a missing
    # toolchain is a skip-with-reason, never a pass and never a fail (FR-5)
    verdict, detail = run_ts(codepoint_ir)
    if verdict == "skip":
        pytest.skip(detail)
    assert verdict == "pass", detail


# --------------------------- present-null vs absent key distinction (#3819)

# The issue's exact scenario: a JSON object where `null` is a meaningful
# value. `value_has_key` must answer "is the key there" for a present-null
# field, which `value_has` / `value_opt` cannot (#3819).
NULLKEY_CONSUMER = """\
use "stdlib/json.rvl" { json_parse }
use "stdlib/value.rvl" { value_has, value_has_key, value_opt, value_keys }

test "present null is a carried key" {
  let v = json_parse("{\\"a\\": null, \\"b\\": 1}")
  assert value_has_key(v, "a")
  assert value_has_key(v, "b")
  assert !value_has_key(v, "c")
  assert value_has(v, "b")
  assert !value_has(v, "a")   // non-null semantics of value_has unchanged
  assert value_opt(v, "a") == None   // value_opt still conflates, as documented
}

test "absent key is not carried" {
  let v = json_parse("{\\"b\\": 1}")
  assert !value_has_key(v, "a")
  assert value_keys(v) == ["b"]
}
"""


@pytest.fixture(scope="module")
def nullkey_ir(tmp_path_factory):
    # value.rvl (the accessor under test) + json.rvl (the only pure-revl way
    # to build a present-null field) beside the consumer, as a real `use`
    # resolves them
    d = tmp_path_factory.mktemp("value_nullkey")
    (d / "stdlib").mkdir()
    for name in ("value.rvl", "json.rvl"):
        (d / "stdlib" / name).write_text(
            (ROOT / "stdlib" / name).read_text(encoding="utf-8"),
            encoding="utf-8")
    main = d / "main.rvl"
    main.write_text(NULLKEY_CONSUMER, encoding="utf-8")
    return compile_files([str(main)])


def test_py_tier_value_has_key_distinguishes_present_null(nullkey_ir):
    verdict, detail = run_py(nullkey_ir)
    assert verdict == "pass", detail


def test_ts_tier_value_has_key_distinguishes_present_null(nullkey_ir):
    # same assertions under vitest when the toolchain is present; a missing
    # toolchain is a skip-with-reason, never a pass and never a fail (FR-5)
    verdict, detail = run_ts(nullkey_ir)
    if verdict == "skip":
        pytest.skip(detail)
    assert verdict == "pass", detail

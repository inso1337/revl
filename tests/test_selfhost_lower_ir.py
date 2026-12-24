"""SEAM 1 (roadmap item 227): the self-hosted lowering gate (selfhost/lower.rvl)
now also PRODUCES the emittable interchange IR, not only the admission verdict.

`lower.rvl::lower_to_ir(src)` is compiled by revl, emitted through the python
backend, executed, and cross-checked STRUCTURALLY against the reference lowering
(`revl.compile_source`, i.e. src/revl/lower.py's `check_and_lower`) over the
emit_py corpus — the exact covered surface the self-host emitters consume. This
is the producer half of what lets item 224's `compile.rvl` drop the reference
`compile_source` from the middle of the native pipeline.

The gate's IR is compared where the native producer covers it:
  * the SERVICES table — byte-identical on every corpus document (methods with
    params/returns/emission, + capabilities for a scoped `emission[..]`, +
    async);
  * each COMPONENT's declaration header — config/requires/provides, byte-
    identical;
  * the component BODY for the simple-component surface (effect/undo/provide over
    required-service calls + literals) — emitted only for the fixtures that stay
    inside that surface (services_basic), and byte-identical there;
  * `ir_version` — from the header-visible feature triggers. One reference
    trigger is body-level only (a stdlib builtin in a component/method body bumps
    the reference to v3, `_has_builtin`), which the header producer cannot see;
    that single corpus case (services_methods) is listed in
    ``VERSION_BODY_DEPENDENT`` and its version is asserted to under-approximate to
    1 rather than match.

The strongest proof is emitter-readiness: the reference python emitter
(backends/python/emit.py) applied to the NATIVE IR must produce the SAME bytes
as when applied to the reference IR (services_basic) — the native IR is emitter-
ready end to end. `source`/`manifest` are environment/link artifacts the covered
emitter surface does not read, so they are outside the projection.

Roadmap item 232 extends this to the whole typed-expression SPINE of module
functions:
  * the `functions` section — every module `fn` with its full lowered body
    (statements + the typed-expression tree), byte-identical to the reference
    over the entire covered corpus. This exercises the annotations the IR
    carries and the checker's inference is projected to reproduce: the
    `operands` tag on typed arithmetic (`+ - * / %` and unary `-`), the `recv`
    tag on `to_int`, match-arm `payload_type` (Opt/Result), the arrow's
    resolved `param_types`/`returns`, `builtin`-vs-`call` dispatch (including
    host-root constructors and the stdlib method table), `len`/`index`/`field`/
    `record`/`record_update`/`interp`/`optcall`, and `let`/`var`/`assign`/`if`/
    `while`/`for`/`return` steps. Record-update (`{ r | .. }`) is read at the
    token level because the shared parser's expression grammar does not carry
    it;
  * the `types` section — user record/variant declarations
    (`{Name: {params, kind, fields|cases}}`), byte-identical.

Emitter-readiness is proven end to end for the function corpus: the reference
python emitter applied to the NATIVE IR produces the SAME bytes as applied to
the reference IR, for every function document.

Roadmap items 242 + 241 complete the last mile:
  * item 242 — the FULL typed COMPONENT/method expression body. The `ir_body`
    surface is no longer item 227's simple slice: it lowers the component
    dialect (`{kind:"name",id}` for a scoped name, `{kind:"config",field}` for a
    config read, a `req`-target call, plain `bin`/`un` with no `operands`,
    `builtin`) across let-effect/effect steps, `emit … compensate` sagas,
    `if`+`fail` guards, `every`/`after` timers (with `interval_ms`), and
    `provide` blocks with full method bodies — byte-identical to the reference
    over every component document. A body-level stdlib builtin now bumps
    `ir_version` to v3 (the lowered node is visible to `_has_builtin`), closing
    the last version gap, so ``VERSION_BODY_DEPENDENT`` is empty;
  * item 241 — the `externs` section. The lexer (selfhost/lexer.rvl) grew a
    `hostbody` token capturing the verbatim brace-balanced `@backend` body, so
    each extern's class/params/returns and raw bodies lower byte-identical.

Emitter-readiness is proven end to end for the component AND externs corpus too.
With that, `lower_to_ir` is COMPLETE for the whole covered surface — function,
component, and extern programs — up to the per-component `source` (input
filename) and top-level `manifest` (linker artifact), which are environment/link
artifacts the covered emitter surface never reads.

Issue #957 adds the `Map` SUBSCRIPT region. The reference frontend lowers a
subscript from the CONTAINER's declared type and stamps an `index` node on a
`Map[K, V]` with `key_type`/`value_type`; the self-host lowering did not, and
this oracle did not notice, because the corpus it globs indexed no `Map` at all.
`maps.rvl` is that document — keyed reads (variable key, literal key, a read
used as the next read's key, nested maps, a map reached through a record field)
next to the `List` reads that must carry neither annotation.

Roadmap item 391 (issue #106) closes the rest of that class. #957 was one
instance of a general shape: the reference frontend annotates the IR from
knowledge no backend has, the self-host lowering does not follow, and the oracle
stays green because the globbed corpus never exercises the path. Running both
frontends over every single-file `.rvl` in the tree (410 documents, not the 36
here) measured 53 such divergences; five families are closed with a corpus
document each, which is the half that stops them regressing:

  * `extern_neighbours.rvl` — the declaration written AFTER an extern. A `pub fn`
    lowered PRIVATE and a `type` dropped out of the `types` section, because
    `p_extern`'s body skip decides where every top-level walker resumes and its
    stop set named only the heads the admission gate reads. Every extern in this
    corpus sat last in its file.
  * `annotated_lets.rvl` — the two markers a declared type puts on its value:
    `_pin_empty_literal` (the annotation threaded onto an EMPTY `List`, which the
    checker types at bottom) and `_mark_widen` at the `let` position. Plus
    `Map.lookup`, the one `_BUILTIN_SIG` row the self-host method table did not
    answer.
  * `adt_inference.rvl` — a `match` whose scrutinee is a constructor APPLICATION
    or a bare nullary case, which the self-host's `infer` typed as unknown, so
    every arm over it lost its `payload_type`.
  * `async_colour.rvl` — the whole-program async colour on a fn entry, the stamp
    an emitter reads to render `async`/`await`.

Issue #1148 is the same shape reached from the DECLARATION side. A transparent
type alias (`type Count = Int`) is erased by the reference before anything
downstream runs (`lower.py`'s `_resolve_type_aliases`), so the IR, the checker
and every backend read `Int` and never `Count`. No document in this corpus had
ever declared one, so both oracles agreed vacuously on the construct while the
self-host producer carried the alias name through untouched — at fn and extern
signatures, service methods, record fields, case payloads, config fields, `let`
annotations and arrow annotations, and in every annotation the erased type
DECIDES (`operands`, `widen`, the empty-literal pin, a keyed `Map` read).
`type_aliases.rvl` and `services_aliases.rvl` are those documents, with
`type_aliases_control.rvl` — the same program with the aliases spelled out —
green on both trees so a broken projection cannot pass for the fix.
"""

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from revl import compile_files, compile_source  # noqa: E402
from _compiled_ir import compiled_ir  # noqa: E402
from revl.errors import RevlError  # noqa: E402

CORPUS_DIR = ROOT / "tests" / "fixtures" / "emit_py_corpus"

# every emit_py corpus document — the covered surface (functions, types,
# externs, and the component/service documents)
CORPUS = sorted(p.name for p in CORPUS_DIR.glob("*.rvl"))

# ir_version triggers the header producer cannot see used to include the one
# body-level trigger (a stdlib-builtin call in a component body bumps the
# reference to v3, `_has_builtin`). Item 242 closes that gap: the now-lowered
# component body makes the `builtin`/`adt` node visible, so the native producer
# bumps v3 too and `ir_version` matches the reference on EVERY corpus document.
VERSION_BODY_DEPENDENT: set[str] = set()

# The function documents whose whole `functions` body is inside the covered
# emitter surface, so the reference python emitter renders the native IR to the
# same bytes as the reference IR (end-to-end emitter-readiness).
FUNCTION_EMIT_READY_DOCS = [
    "arith.rvl", "control.rvl", "strings.rvl", "records.rvl", "result.rvl",
    "optionals.rvl", "floats.rvl", "mixed.rvl", "hostroots.rvl", "types.rvl",
    "maps.rvl", "annotated_lets.rvl", "adt_inference.rvl",
    "extern_neighbours.rvl", "async_colour.rvl",
    "type_aliases.rvl", "type_aliases_control.rvl",
    "generics.rvl", "variant_multiline.rvl", "else_if.rvl", "arrows.rvl",
    "async_arrow_arg.rvl",
    "events.rvl", "braceless.rvl", "record_writes.rvl", "reserved_keys.rvl",
    "destructure.rvl", "branch_values.rvl",
]

# The component documents whose whole activation/method body is now lowered
# byte-exact (item 242): effect/let-effect, emit+compensate sagas, if+fail
# guards, timers, and provide-method bodies over the component dialect. Every
# one carries a `body` and is emitter-ready end to end.
COMPONENT_DOCS = [
    "services_basic.rvl", "services_config.rvl", "services_body.rvl",
    "services_methods.rvl", "services_method_effects.rvl", "services_timers.rvl",
    "provide_returns.rvl",
    # issue #1369: the `"unit": "ui"` mark on a method that crosses a
    # computer-use verb, and its absence on one that crosses none
    "ui_unit.rvl",
    # issue #2715 review: the component stratum's mixed-equality widen, which
    # the native producer must stamp on the same operand as the reference
    # ("widen" on the operand, never on the `bin` node). The document is an
    # emitter oracle and sits outside the census directories.
    "../../noncensus_corpus/services_int_float_equality.rvl",
]

# The document whose `externs` section is lowered byte-exact (item 241): the
# verbatim `@py` bodies come from the lexer's new `hostbody` token.
EXTERN_DOCS = ["externs.rvl"]

# item 421 F6 / item 256 §7: the declaration-side `Secret[T]` MARKING, now
# carried by the self-host frontend (`selfhost/lower.rvl`) exactly as
# `src/revl/taint.py` carries it for the reference. `Secret[T]` is a qualifier,
# not a type constructor: it is stripped off every declared type and leaves a
# flag behind, so the native and reference IR agree on both halves — the bare
# `type`/`returns` spelling AND the four stamps a backend reads
# (`params[i]["secret"]`, `secret_return`, `secret_witness`, a config field's
# `secret`). The gap this replaces was strict-xfail on `secrets.rvl`; the
# marking lands with `secrets_nested.rvl` added FIRST and failing. Both
# documents now run through the SAME unmarked projections as every other corpus
# document, which is the only statement of parity worth having.


def _corpus_params(gap: dict[str, str]):
    """The corpus, with the documents a NAMED self-host gap covers marked
    strict-xfail so the gap cannot be forgotten OR silently outlived."""
    return [
        pytest.param(name, marks=pytest.mark.xfail(strict=True, reason=gap[name]))
        if name in gap else name
        for name in CORPUS
    ]


# item 445: the reference frontend proves UNIQUE OWNERSHIP of an accumulation
# local once (`src/revl/ownership.py`) and stamps the answer on the IR —
# `"unique"` on a self-rebinding `assign`, `"unique_birth"` on the `let` that
# would need the defensive copy — instead of each emitter re-deriving the same
# aliasing rule (the go and python tiers had written it twice). The self-host
# lowering gate streams tokens straight to IR JSON in one pass, so it grew a
# SECOND scan over the same body tokens (`selfhost/lower.rvl`'s `own_*` block)
# that builds the small statement view the FORWARD DATAFLOW needs, runs the
# flow-sensitive analysis with a fixpoint over each loop back edge, and stamps the
# decided markers where the streaming producer emits the assign/let. The native
# IR now carries the same markers as the reference over the whole corpus — the
# one document with an in-place accumulation loop, `transforms.rvl`'s `list_map` /
# `list_filter`, agrees byte-for-byte, so the gap that stood strict-xfail here is
# CLOSED and the corpus runs through the same unmarked projection as every other
# document. (The whole-program retention summary — item 445 (b) — and the
# token-level record-update write shape are the remaining follow-ons; both only
# ever WITHHOLD a marker the corpus does not exercise, never add a wrong one.)
CORPUS_UNIQUE_AWARE = CORPUS

# item 429 / item 386: the extern DECLARATION shapes `witnessed.rvl` carries.
# The `externs`-section half of the gap is CLOSED (`selfhost/lower.rvl`'s
# `ir_extern` now lowers them to the reference's `_lower_externs` shape):
#   * an `undo`/`compensate` clause on an extern lowers its inverse EXPRESSION
#     with the same `expr_at`/`lir_expr` ladder a fn body uses, plus the item-309
#     `undo_idempotent`/`undo_read`/`register` stamps;
#   * a capability tag on a `witnessed`/`emission` class (`witnessed[fs]`,
#     `emission[net]`, item 343) lowers to `capabilities: [...]`;
#   * the `witnessed` class lowers the item-243 transactional descriptor
#     (`entry_kind`/`revertible`/`ok_conditional`/`witness`).
# The REMAINING half is the admission gate's parse refusal of the `witnessed`
# class and the capability tag (`BAD|expected fn after extern`) — a FALSE REFUSAL
# recorded on the gate side in tests/test_selfhost_compile.py's NATIVE_GATE_GAPS.
# `lower_to_ir` runs additive to and independent of the gate, so the externs
# section is now byte-exact against the reference even while the gate half stands.
EXTERN_DECL_GAP: dict[str, str] = {}

CORPUS_EXTERN_AWARE = _corpus_params(EXTERN_DECL_GAP)


# ---------------------------------------------------------------- harness

def _exec_emitted() -> dict:
    ir = compiled_ir(ROOT / "selfhost" / "lower.rvl")
    assert ir["ir_version"] == 3
    spec = importlib.util.spec_from_file_location(
        "pyemit_selfhost_lower_ir", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # PEP 562
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        namespace = {}
        exec(compile(module.emit(ir), "selfhost_lower_ir.py", "exec"), namespace)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    return namespace


@pytest.fixture(scope="module")
def ns():
    return _exec_emitted()


@pytest.fixture(scope="module")
def lower_to_ir(ns):
    return ns["lower_to_ir"]


@pytest.fixture(scope="module")
def lower_to_ir_at(ns):
    return ns["lower_to_ir_at"]


def _reference_emit():
    spec = importlib.util.spec_from_file_location(
        "pyemit_reference_lower_ir", ROOT / "backends" / "python" / "emit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _headers(components):
    """The declaration-header projection of a component list."""
    return [
        {"name": c["name"], "source": c.get("source"), "config": c["config"],
         "requires": c["requires"], "provides": c["provides"]}
        for c in components
    ]


def test_selfhosted_lower_ir_in_file_tests_pass(ns):
    """The .rvl file's own `test` blocks (incl. the new lower_to_ir cases, which
    pin the exact JSON) run — and pass — under the python backend."""
    tests = ns.get("REVL_TESTS")
    assert tests and len(tests) >= 16, "expected the file's test blocks in REVL_TESTS"
    lower_to_ir_cases = [name for name, _ in tests if "lower_to_ir" in name]
    assert len(lower_to_ir_cases) >= 4, lower_to_ir_cases
    for name, fn in tests:
        fn()  # the block's asserts fire here; a failure raises


def test_native_ir_annotates_a_map_subscript(lower_to_ir):
    """Issue #957 — a subscript is lowered from the CONTAINER's declared type.

    An `index` node whose target is a declared `Map[K, V]` carries `key_type`
    and `value_type`, which is how a backend tells a keyed read from the
    positional `List` read every subscript arm was written for. The reference
    frontend started stamping them without the self-host lowering following, and
    the byte-agreement oracle stayed green because no corpus document indexed a
    `Map` at all — `tests/fixtures/emit_py_corpus/maps.rvl` is that document, and
    this pins the annotation itself next to the `List` read that must NOT carry
    it."""
    source = (
        "fn keyed(m: Map[Str, Int], k: Str) -> Int { return m[k] }\n"
        "fn positional(xs: List[Int], i: Int) -> Int { return xs[i] }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    keyed = reference[0]["body"][-1]["expr"]
    assert keyed["key_type"] == "Str" and keyed["value_type"] == "Int"
    assert "key_type" not in reference[1]["body"][-1]["expr"]
    assert native == reference


def test_native_ir_erases_a_transparent_type_alias(lower_to_ir):
    """Issue #1148 — `type Count = Int` is a TRANSPARENT alias, and the reference
    substitutes it at every declaration site and drops the declaration before the
    IR is written (`_resolve_type_aliases`), so nothing downstream ever sees the
    name. The self-host producer carried it through, and this corpus declared no
    alias at all, so the byte-agreement projections had nothing to compare.

    Each site the reference's sweep covers is pinned here beside the reference's
    own answer, including the annotations the ERASED type decides rather than
    spells: `operands` on arithmetic over two aliased parameters is `Int`, not
    absent."""
    source = (
        "type Count = Int\n"
        "type Ids = List[Count]\n"
        "type Tally = Count\n"
        "type Row = { id: Count }\n"
        "type Found = Hit(Count) | Missing\n"
        "extern pure fn bump(n: Count) -> Count = @py { return n + 1 }\n"
        "fn add(a: Count, b: Count) -> Tally { return a + b }\n"
        "fn first(xs: Ids) -> Count { return xs[0] }\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert reference["functions"][0]["params"][0]["type"] == "Int"
    assert reference["functions"][0]["returns"] == "Int"
    assert reference["functions"][0]["body"][-1]["expr"]["operands"] == "Int"
    assert reference["functions"][1]["params"][0]["type"] == "List[Int]"
    assert reference["externs"][0]["returns"] == "Int"
    assert reference["types"] == {
        "Row": {"params": [], "kind": "record", "fields": {"id": "Int"}},
        "Found": {"params": [], "kind": "variant",
                  "cases": [{"name": "Hit", "payload": "Int"},
                            {"name": "Missing", "payload": None}]},
    }
    for section in ("functions", "types", "externs", "ir_version"):
        assert native[section] == reference[section], section


def test_native_ir_erases_a_transparent_type_alias_in_a_hole(lower_to_ir):
    """Issue #2514: the reference's alias sweep walks every node by field, so
    the `hole[Count]` annotation inside a body is erased like any other
    (`_ANNOTATION_FIELDS` lists `ExprHole.type`). The self-host's `hole_json`
    wrote the annotation as spelled; both must say `Int`."""
    source = (
        "type Count = Int\n"
        "fn helper(x: Int) -> Int { return hole[Count] \"a function body\" }\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    hole = reference["functions"][0]["body"][0]["expr"]
    assert hole["kind"] == "hole" and hole["type"] == "Int"
    assert native["functions"] == reference["functions"]


def test_native_ir_keeps_a_single_case_nominal(lower_to_ir):
    """The other side of #1148's classifier. `type Status = Pending` names no
    declared type and no builtin, which is where TypeScript raises TS2304 — so
    revl keeps its own one-case-variant reading and the name SURVIVES. Erasing by
    the shape of the right-hand side rather than by the reference's
    `_alias_target` question would take this entry out of the `types` section
    with it."""
    source = "type Status = Pending\nfn hold(s: Status) -> Status { return s }\n"
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert reference["types"]["Status"]["cases"] == [
        {"name": "Pending", "payload": None}]
    assert reference["functions"][0]["returns"] == "Status"
    for section in ("functions", "types", "ir_version"):
        assert native[section] == reference[section], section


def test_native_ir_keeps_the_declaration_after_an_extern(lower_to_ir):
    """Item 391 — `p_extern`'s body skip decides where every top-level walker
    RESUMES, and its stop set named only the heads the admission gate reads.

    So a `pub fn` written after an extern resumed at the `fn` with the `pub`
    already consumed and lowered PRIVATE, and a `type` written after one was
    skipped straight out of the `types` section. Both are silent — the IR stays
    well formed, it just is not the reference's — and every extern in the corpus
    sat last in its file, so no document held the ordering.
    `tests/fixtures/emit_py_corpus/extern_neighbours.rvl` is that document."""
    source = (
        "extern pure fn h(s: Str) -> Str = @py { return s }\n"
        "type T = { a: Int }\n"
        "pub fn render(l: Str) -> Str { return h(l) }\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert reference["functions"][0]["public"] is True
    assert reference["types"] == {"T": {"params": [], "kind": "record",
                                        "fields": {"a": "Int"}}}
    assert native["functions"] == reference["functions"]
    assert native["types"] == reference["types"]


def test_native_ir_pins_an_empty_collection_literal(lower_to_ir):
    """Item 391 — an annotated `let`/`var` is a checking position, so the
    reference threads the author's annotation onto an EMPTY collection literal
    (`_pin_empty_literal`): the checker types the literal at bottom and a
    positional emitter has no element to infer from. The self-host pinned the
    empty `Map` and not the empty `List`; a non-empty literal takes neither."""
    source = (
        "fn empty() -> List[Int] { let xs: List[Int] = [] return xs }\n"
        "fn full() -> List[Int] { let ys: List[Int] = [1] return ys }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][0]["value"]["expected"] == "List[Int]"
    assert "expected" not in reference[1]["body"][0]["value"]
    assert native == reference


def test_native_ir_carries_an_explicit_type_parameter_list(lower_to_ir):
    """Issue #2545: the author's `[Elem]` list rides the IR fn as
    `type_params`, in declaration order, so the go and rust tiers can tell a
    listed `Elem` from an opaque nominal type. A fn with no list carries no
    key, so its IR is unchanged."""
    source = (
        "fn first[Elem](xs: List[Elem]) -> Elem { return xs[0] }\n"
        "fn second[Key, Val](k: Key, v: Val) -> Val { return v }\n"
        "fn id[T](x: T) -> T { return x }\n"
        "fn plain(x: Int) -> Int { return x }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert [f.get("type_params") for f in reference] == [
        ["Elem"], ["Key", "Val"], ["T"], None]
    assert native == reference


def test_native_ir_pins_a_call_with_a_return_only_type_parameter(lower_to_ir):
    """Issue #2545: an annotated `let`/`var` pins a call whose callee has a
    type parameter only its return mentions (`fn empty[T]() -> List[T]`)
    with the annotation, as it pins an empty literal: no argument can bind
    the parameter and the IR `let` keeps no annotation. A call whose type
    parameters the arguments bind, and an unannotated `let`, carry nothing."""
    source = (
        "fn empty[T]() -> List[T] { return [] }\n"
        "fn wrap[T](x: T) -> List[T] { return [x] }\n"
        "fn conv[A, B](a: A) -> List[B] { return [] }\n"
        "fn f() -> Int {\n"
        "  let xs: List[Int] = empty()\n"
        "  var ys: List[Str] = conv(1)\n"
        "  let zs: List[Int] = wrap(1)\n"
        "  let ws = wrap(2)\n"
        "  return xs.length() + ys.length() + zs.length() + ws.length()\n"
        "}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    lets = [s["value"] for s in reference[3]["body"] if s["step"] == "let"]
    assert [v.get("expected") for v in lets] == [
        "List[Int]", "List[Str]", None, None]
    assert native == reference


def test_native_ir_marks_a_width_coercion_on_an_annotated_let(lower_to_ir):
    """Item 391 — `_mark_widen` runs at the same annotated-`let` position it runs
    at for a call argument and a return. The self-host carried the argument and
    return halves and not this one, so `let w: Int = <Int32>` reached the tiers
    that keep the widths apart as a bare node."""
    source = (
        "fn widened(n: Int32) -> Int { let w: Int = n return w }\n"
        "fn floated(n: Int) -> Float { let f: Float = n return f }\n"
        "fn plain(n: Int) -> Int { let k: Int = n return k }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][0]["value"]["widen"] == "Int"
    assert reference[1]["body"][0]["value"]["widen"] == "Float"
    assert "widen" not in reference[2]["body"][0]["value"]
    assert native == reference


def test_native_ir_types_a_constructor_in_scrutinee_position(lower_to_ir):
    """Item 391 — a match arm's `payload_type` is read off the scrutinee's
    INFERRED type, so a constructor APPLICATION used directly as the scrutinee
    has to type the same way a local holding one does.

    The self-host's `infer` had no ADT arm at all: a constructor call and a bare
    nullary case both typed as unknown, so every arm over them lost the
    annotation that gives its binder a type. Every match in the corpus went
    through a declared parameter, which is why the oracle never disagreed.
    `tests/fixtures/emit_py_corpus/adt_inference.rvl` is that document."""
    source = (
        "type Tree = Leaf | Node(Int)\n"
        "fn applied(x: Int) -> Int { return match Node(x) { Node(v) => v, Leaf => 0 } }\n"
        "fn builtin() -> Int { return match Ok(1) { Ok(o) => o, Err(e) => 0 } }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][0]["expr"]["arms"][0]["payload_type"] == "Int"
    # `Ok(1)` types `Result[Int, Any]`: the argument reaches the arm that binds
    # it, and the other side of the Result stays `Any`.
    ok_arms = reference[1]["body"][0]["expr"]["arms"]
    assert [a["payload_type"] for a in ok_arms] == ["Int", "Any"]
    assert native == reference

    # issue #2472: an INLINE user generic variant scrutinee (`match Jj(1)`)
    # types `Mb[Int]` rather than the bare head. Since #3051,
    # `_variant_case_payload` substitutes the scrutinee's type arguments, so
    # the `Jj(v)` arm binds `Int` (not the declared `T`) and the payload-less
    # `Nn` arm carries none. The self-host lowering mirrors the substitution,
    # so both producers agree (issue #3772).
    generic = (
        "type Mb[T] = Jj(T) | Nn\n"
        "fn inline() -> Int { return match Jj(1) { Jj(v) => v, Nn => 0 } }\n"
    )
    gen_ref = compile_source(generic)["functions"]
    gen_native = json.loads(lower_to_ir(generic))["functions"]
    gen_arms = gen_ref[0]["body"][0]["expr"]["arms"]
    assert gen_arms[0]["payload_type"] == "Int"
    assert "payload_type" not in gen_arms[1]
    assert gen_native == gen_ref


def test_native_ir_types_a_map_lookup(lower_to_ir):
    """Item 391 — `lookup` was the one `_BUILTIN_SIG` row the self-host method
    table did not answer, so the `Opt[V]` it returns typed as unknown and the
    `match` that always follows it lost the arm's `payload_type`."""
    source = (
        "fn find(m: Map[Str, Int], k: Str) -> Int {\n"
        "  let hit = m.lookup(k)\n"
        "  return match hit { Some(v) => v, None => 0 }\n"
        "}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][1]["expr"]["arms"][0]["payload_type"] == "Int"
    assert native == reference


def test_native_ir_colours_an_async_function(lower_to_ir):
    """Item 391 — the async colour is a whole-program fixed point over the call
    graph, and `"async": true` on a fn entry is the only thing that tells an
    emitter to render `async`/`await`. The self-host's streaming function
    producer decided each declaration on its own and so stamped nothing, even
    though the gate half of the same file already computes that closure for its
    A1 verdicts; it now reads that one rather than deriving a second.
    `tests/fixtures/emit_py_corpus/async_colour.rvl` is the corpus document."""
    source = (
        "extern emission async fn hf(p: Str) -> Str = @py { return p }\n"
        "fn one(p: Str) -> Str { return hf(p) }\n"
        "fn two(p: Str) -> Str { return one(p) }\n"
        "fn plain(n: Int) -> Int { return n + 1 }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert [fn.get("async") for fn in reference] == [True, True, None]
    assert native == reference


def test_native_ir_preserves_function_visibility(lower_to_ir):
    source = (
        "pub fn exported(n: Int) -> Int { return n + 1 }\n"
        "fn internal(n: Int) -> Int { return n - 1 }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert [fn["public"] for fn in reference] == [True, False]
    assert native == reference


def test_native_ir_preserves_visibility_of_a_pub_verified_fn(lower_to_ir):
    """Issue #3107: the `verified` prefix sits between `pub` and `fn`, so a
    walker that only looked for `pub fn` reached the `fn` with the visibility
    already consumed and stamped the function PRIVATE. The reference's
    `fn_decl(True, verified)` keeps it public.

    The `verified` IR field itself is left out of this comparison: the native
    producer does not stamp it (the native compiler refuses a `verified fn`
    before emitting), and this test is about the visibility the walker reads.
    """
    source = "pub verified fn exported(n: Int) -> Int { return n + 1 }\n"
    reference = compile_source(source)["functions"][0]
    native = json.loads(lower_to_ir(source))["functions"][0]
    assert reference["public"] is True
    assert native["public"] is True
    assert native["name"] == "exported"
    for key in ("params", "returns", "body"):
        assert native[key] == reference[key], key


@pytest.mark.parametrize("prefix", ["", "pub "])
@pytest.mark.parametrize("signature", ["(n: Int) -> Int", "()"])
def test_native_ir_preserves_plain_function_cache(lower_to_ir, prefix, signature):
    body = "return n + 1" if "n:" in signature else ""
    source = (
        f"{prefix}fn cached{signature} cache pure {{ {body} }}\n"
        f"fn plain{signature} {{ {body} }}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["cache"] == {"class": "pure_fn"}
    assert "cache" not in reference[1]
    assert native == reference


def test_native_ir_infers_nominal_record_field_operands(lower_to_ir):
    source = (
        "type Outer = { child: Pair, length: Float }\n"
        "type Pair = { x: Int, y: Int }\n"
        "fn sum(p: Outer, ps: List[Pair]) -> Int {\n"
        "  let pair = p.child\n"
        "  return pair.x + ps[0].y\n"
        "}\n"
        "fn widened(p: Outer) -> Float { return p.length + p.child.x }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][-1]["expr"]["operands"] == "Int"
    assert reference[1]["body"][-1]["expr"]["operands"] == "Float"
    assert native == reference


def test_native_ir_stamps_operands_over_a_generic_call(lower_to_ir):
    """A call to a generic sibling fn types as the signature's result with the
    type arguments the call binds substituted in (typecheck.py's `unify` and
    `substitute`), so an operator over it stamps `operands`. The native env
    bound the callee's name to its unmarked `(T) -> T` row and read `T` back,
    which stamped nothing: `xs[0] + id(-1)` reached the go and rust emitters
    as a host `+` where the reference emits the checked add. A type parameter
    bound through `Opt[T]` and a partial binding (`pair`'s `A`) go the same
    way, in a module fn and in a provide method alike, and so does a generic
    call in scrutinee position: the arm's `payload_type` is read off the
    substituted result (`_expr_static_type` is `infer_ast`, which reads the
    signature table), so a component `match some_of(n)` binds `Int`, not
    `T`."""
    source = (
        "fn id[T](x: T) -> T { return x }\n"
        "fn some_of[T](x: T) -> Opt[T] { return Some(x) }\n"
        "fn or_else[T](o: Opt[T], d: T) -> T {\n"
        "  return match o { Some(v) => v, None => d }\n"
        "}\n"
        "fn pair[A, B](a: A, b: B) -> List[B] { return [b] }\n"
        "fn f(xs: List[Int]) -> Int { return xs[0] + id(-1) }\n"
        "fn g() -> Int { return or_else(some_of(9), 0) + pair(\"s\", 5)[0] }\n"
        "service Calc { fn add(n: Int) -> Int fn bump(n: Int) -> Int }\n"
        "component Adder provides calc: Calc {\n"
        "  provide calc {\n"
        "    fn add(n: Int) -> Int { return n + id(1) }\n"
        "    fn bump(n: Int) -> Int {\n"
        "      return match some_of(n) { Some(v) => v + 1, None => 0 }\n"
        "    }\n"
        "  }\n"
        "}\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    fns = reference["functions"]
    assert fns[4]["body"][0]["expr"]["operands"] == "Int"
    assert fns[5]["body"][0]["expr"]["operands"] == "Int"
    methods = reference["components"][0]["body"][0]["methods"]
    assert methods[0]["body"][0]["expr"]["operands"] == "Int"
    some_arm = methods[1]["body"][0]["expr"]["arms"][0]
    assert some_arm["payload_type"] == "Int"
    assert some_arm["body"]["operands"] == "Int"
    assert native["functions"] == fns
    assert native["components"] == reference["components"]


def test_native_ir_stamps_expected_on_a_component_let(lower_to_ir):
    """An annotated provide-method `let`/`var` pins its value the way
    `_lower_provide` does: an empty `List[..]` literal and an empty `Map` take
    the declared type as `expected` (`_pin_empty_literal`, an alias resolved
    first), a generic record literal takes it too (`_pin_record_expected`), and
    a non-empty list takes nothing. The binding also holds the declared type,
    so `m[k] + 1` stamps `operands`. The native producer dropped the
    annotation, which left the go tier guessing `[]int64{}` for a
    `List[Str]`."""
    source = (
        "type Names = List[Str]\n"
        "type Bx[T] = { v: T }\n"
        "service Dup { fn dup(k: Str) -> Int }\n"
        "component D provides dup: Dup {\n"
        "  provide dup {\n"
        "    fn dup(k) {\n"
        "      let xs: List[Str] = []\n"
        "      var m: Map[Str, Int] = Map.empty()\n"
        "      let c: Names = []\n"
        "      let d: List[Int] = [1]\n"
        "      let b: Bx[List[Int]] = { v: [] }\n"
        "      let w = m[k] + 1\n"
        "      return w\n"
        "    }\n"
        "  }\n"
        "}\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    body = reference["components"][0]["body"][0]["methods"][0]["body"]
    assert body[0]["value"]["expected"] == "List[Str]"
    assert body[1]["value"]["expected"] == "Map[Str, Int]"
    assert body[2]["value"]["expected"] == "List[Str]"
    assert "expected" not in body[3]["value"]
    assert body[4]["value"]["expected"] == "Bx[List[Int]]"
    assert body[5]["value"]["operands"] == "Int"
    assert native["components"] == reference["components"]


def test_native_ir_pins_a_block_arm_let_as_the_reference(lower_to_ir):
    """An annotated `let` in a component block arm (`_lower_component_block_arm`)
    takes the generic-record pin and nothing else: `{ v: z }` at `Bx[Int]`, at
    `Bx[List[Int]]` and at the alias `B` carries `expected`, while an empty list
    at `List[Int]` does not. The binding holds the annotation with its alias
    resolved, so `mm[k] + 1` over `let mm: M = m` stamps `operands`."""
    head = (
        "type Sw = On | Off(Int)\n"
        "type M = Map[Str, Int]\n"
        "type Bx[T] = { v: T }\n"
        "type B = Bx[Int]\n"
        "service Dup { fn dup(k: Str, s: Sw) -> Int }\n"
        "component D provides dup: Dup {\n"
        "  provide dup {\n"
        "    fn dup(k, s) {\n"
        "      var m: Map[Str, Int] = Map.empty()\n"
    )
    arms = {
        "Bx[Int]": "let b: Bx[Int] = { v: z }\n b.v",
        "Bx[List[Int]]": "let b: Bx[List[Int]] = { v: [z] }\n b.v[0]",
        "B": "let b: B = { v: z }\n b.v",
        "List[Int]": "let e: List[Int] = []\n z + e.length()",
        "M": "let mm: M = m\n mm[k] + 1",
    }
    pins = {"Bx[Int]": "Bx[Int]", "Bx[List[Int]]": "Bx[List[Int]]",
            "B": "Bx[Int]", "List[Int]": None, "M": None}
    for ty, arm in arms.items():
        source = (head + "      return match s { Off(z) => { " + arm
                  + " }, _ => 0 }\n    }\n  }\n}\n")
        reference = compile_source(source)
        native = json.loads(lower_to_ir(source))
        do = reference["components"][0]["body"][0]["methods"][0]["body"][1]
        do = do["expr"]["arms"][0]["body"]
        assert do["stmts"][0]["value"].get("expected") == pins[ty], ty
        if ty == "M":
            assert do["tail"]["operands"] == "Int"
        assert native["components"] == reference["components"], ty


@pytest.mark.parametrize("source", [
    "fn caller(x: Int) -> Int { let f = later return f(x) + 1 }\n"
    "pub fn later(x: Int) -> Int { return x }\n",
    "fn caller(f: ((Int) -> Int) -> Int, g: (Int) -> Int) -> Int {\n"
    "  return f(g) + g(1)\n"
    "}\n",
    "fn caller(f: () -> (() -> Int)) -> Int { return f()() + 1 }\n",
    "type Handler = { run: () -> Int }\n"
    "fn caller(h: Handler) -> Int { let f = h.run return f() + 1 }\n",
])
def test_native_ir_infers_callable_results(lower_to_ir, source):
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][-1]["expr"]["operands"] == "Int"
    assert native == reference


# Issue #2945: every arithmetic shape over an extern call. The reference types
# the call from its declared signature, so the `operands` tag lands on the
# arithmetic and the python backend wraps it in the Int bound check. The
# self-host `case_binds` table bound a module `fn`'s name to its signature but
# SKIPPED an `extern`, so each of these reached the IR unannotated and lost the
# check. `bump(x) / 2` keeps Int operands but yields Float, which is why the
# return type is written per shape rather than fixed.
_EXTERN_ARITHMETIC_SHAPES = [
    ("return 1 + bump(x)", "Int"),
    ("return bump(x) + 1", "Int"),
    ("return bump(x) * 2", "Int"),
    ("return 2 - bump(x)", "Int"),
    ("return bump(x) / 2", "Float"),
    ("return bump(x) % 2", "Int"),
    ("return -bump(x)", "Int"),
    ("let y = bump(x) + 1 return y", "Int"),
    ("let y = bump(x) return y + 1", "Int"),
]


@pytest.mark.parametrize("body,returns", _EXTERN_ARITHMETIC_SHAPES,
                         ids=[shape[0] for shape in _EXTERN_ARITHMETIC_SHAPES])
def test_native_ir_types_arithmetic_over_an_extern_call(lower_to_ir, body, returns):
    source = (
        "extern pure fn bump(n: Int) -> Int = @py { return n + 1 }\n"
        f"pub fn f(x: Int) -> {returns} {{ {body} }}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert '"operands": "Int"' in json.dumps(reference)
    assert native == reference


def test_native_ir_lets_a_parameter_shadow_an_extern(lower_to_ir):
    """The extern rows go UNDER the parameters. The reference's `infer_ast`
    reads `tenv` before its signature table, so a parameter spelled like an
    extern is an `Int` local, not the extern's function type; a
    `fn f(bump: Int)` was read as the function and lost the `operands` tag on
    `bump + 1` (issue #2945)."""
    source = (
        "extern pure fn bump(n: Int) -> Int = @py { return n + 1 }\n"
        "pub fn f(bump: Int) -> Int { return bump + 1 }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][-1]["expr"]["operands"] == "Int"
    assert native == reference


@pytest.mark.parametrize("actual,expected", [
    ("Int", "Float"), ("Int32", "Float"), ("Int32", "Int"),
])
def test_native_ir_marks_numeric_return_widening(lower_to_ir, actual, expected):
    source = f"fn widened(x: {actual}) -> {expected} {{ return x }}"
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][0]["expr"]["widen"] == expected
    assert native == reference


CODEC_DOC = ROOT / "tests" / "noncensus_corpus" / "codec_decode_encode.rvl"


def test_native_ir_lowers_decode_and_encode(lower_to_ir):
    """Issue #3611: `decode T from v` lowers to a `decode` node carrying the
    `validated` boundary's schema for `T`, and `encode v` to an `encode` node
    carrying the static type of `v`, on the self-host frontend exactly as on
    the reference."""
    source = CODEC_DOC.read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(source))
    reference = compile_source(source)
    assert native["functions"] == reference["functions"]
    assert native["types"] == reference["types"]
    kinds = json.dumps(native["functions"])
    assert '"kind": "decode"' in kinds and '"kind": "encode"' in kinds


CODEC_REFUSED_HEAD = (
    "type DecodeError = { path: Str, expected: Str, found: Str }\n"
    "type Scores = { scores: Map[Int, Str] }\n"
    "type Login = { user: Str, token: Secret[Str] }\n"
    "type Tree = { label: Str, kids: List[Tree] }\n"
)


@pytest.mark.parametrize("fn", [
    "fn f(v: Any) -> Result[Scores, DecodeError] { return decode Scores from v }",
    "fn f(v: Any) -> Result[Login, DecodeError] { return decode Login from v }",
    "fn f(v: Any) -> Result[Tree, DecodeError] { return decode Tree from v }",
    "fn f(s: Scores) -> Any { return encode s }",
    "fn f(l: Login) -> Any { return encode l }",
    "fn f(t: Tree) -> Any { return encode t }",
    "fn f(v: Any) -> Any { return encode v }",
    # a value declared `Secret[_]`, bare, nested or through a `let`
    "fn f(s: Secret[Str]) -> Any { return encode s }",
    "fn f(xs: List[Secret[Str]]) -> Any { return encode xs }",
    "fn f(s: Secret[Str]) -> Any {\n  let t = s\n  return encode t\n}",
    # an extern's `Secret[_]` return, through a `let`
    "extern pure fn api_key() -> Secret[Str] = @py { return 'k' } = @ts { return 'k'; }\n"
    "fn f() -> Any {\n  let k = api_key()\n  return encode k\n}",
])
def test_native_ir_never_lowers_a_codec_the_reference_refuses(lower_to_ir, fn):
    """Issue #3611: a `decode`/`encode` of a type the reference refuses (a
    non-Str map key, a secret member, a recursive type, `Any`) is never a
    codec node on the self-host frontend: it lowers to `bad`."""
    source = CODEC_REFUSED_HEAD + fn + "\n"
    with pytest.raises(RevlError):
        compile_source(source)
    body = json.dumps(json.loads(lower_to_ir(source))["functions"])
    assert '"kind": "decode"' not in body and '"kind": "encode"' not in body
    assert '"kind": "bad"' in body


@pytest.mark.parametrize("body", [
    "return Map.empty()",
    "let m: Map[Str, Int] = Map.empty() return m",
])
def test_native_ir_lowers_empty_map(lower_to_ir, body):
    source = f"fn empty_map() -> Map[Str, Int] {{ {body} }}"
    assert json.loads(lower_to_ir(source))["functions"] == compile_source(source)["functions"]


@pytest.mark.parametrize("modifiers", [
    "emission idempotent", "idempotent emission",
    "async emission idempotent", "idempotent emission[db] async",
])
def test_native_ir_preserves_idempotent_service_methods(lower_to_ir, modifiers):
    source = f"service Store {{ {modifiers} fn put(value: Int) -> Int }}"
    native = json.loads(lower_to_ir(source))
    reference = compile_source(source)
    assert native["services"] == reference["services"]
    assert native["ir_version"] == reference["ir_version"] == 3


@pytest.mark.parametrize("service,method", [
    ("fn twice(f: (Int) -> Int, n: Int) -> Int", "fn twice(f, n) = f(f(n))"),
    ("fn apply(f: (Int) -> Int, n: Int) -> Int", "fn apply(f, n) = f(n)"),
    # a module fn of the same name stays in scope, and the PARAMETER is the
    # callee (issue #1823's owner ruling on #2544), in both type spellings
    ("fn go(f: (Int) -> Int, n: Int) -> Int", "fn go(f, n) = f(n)"),
    ("fn go(f: Fn[Int, Int], n: Int) -> Int", "fn go(f, n) = f(n)"),
])
def test_native_ir_lowers_a_call_on_a_function_valued_parameter(
        lower_to_ir, service, method):
    """Issue #1823: `f(n)` on a provide method's function-valued parameter made
    `cir_fncall` refuse (no module callable named `f`), and a failed method
    drops the WHOLE component `body`, so the native chain emitted the component
    with no provision. The reference lowers the callee as an expression: a
    `call` on the parameter's `name` node.

    Issue #2544's ruling: that is true even when a module `fn f` is in scope.
    Every parametrised case pins the callee SHAPE here, not only the
    native/reference byte equality, so a lowering that read the module fn while
    both producers agreed would still fail this test."""
    prelude = "fn f(x: Int) -> Int { return x } " if method.startswith("fn go") else ""
    source = (f"{prelude}service M {{ {service} }} "
              f"component C provides m: M {{ provide m {{ {method} }} }}")
    native = json.loads(lower_to_ir(source))["components"][0]
    reference = compile_source(source)["components"][0]
    assert "body" in native
    assert native["body"] == reference["body"]
    # the callee is the parameter's scoped `name` node, never the module `fn`
    ret = reference["body"][0]["methods"][0]["body"][0]
    assert ret["step"] == "return"
    assert ret["expr"]["callee"] == {"kind": "name", "id": "f"}


@pytest.mark.parametrize("returns,body", [
    ("Shape", "Dot"),
    ("Shape", "b ? Circle(1) : Dot"),
    ("Int", "area(Dot)"),
    ("Int", "match (b ? Dot : Circle(2)) { Dot => 0, Circle(r) => r }"),
    # the payload case already lowered, kept as the control
    ("Shape", "Circle(1)"),
])
def test_native_ir_lowers_a_nullary_case_in_a_component(lower_to_ir, returns, body):
    """Issue #1840: a nullary user case used as a value (`Dot`) made
    `cir_expr`'s `Var` arm refuse, so the whole component `body` was dropped.
    The reference reads a nullary user case ahead of the scope and writes the
    `adt` node with no args, the node the module-fn path writes."""
    source = ("type Shape = Dot | Circle(Int) "
              "fn area(s: Shape) -> Int { return match s { Dot => 0, Circle(r) => r } } "
              f"service S {{ fn w(b: Bool) -> {returns} }} "
              f"component C provides s: S {{ provide s {{ fn w(b) = {body} }} }}")
    native = json.loads(lower_to_ir(source))["components"][0]
    reference = compile_source(source)["components"][0]
    assert "body" in native
    assert native["body"] == reference["body"]


@pytest.mark.parametrize("body", [
    "let g = (x: Int) => x + 1 return n",
    "let g = (x: Int) => x + 1 return g(n)",
    # a `let` and a `var` of the method, read by name: `captures` stays empty
    "let k = n + 1 let g = (x: Int) => x + k return g(n)",
    "var k = n + 1 k = k + 2 let g = (x) => x + k + n return g(n)",
    "let g = (x: Int) => (y: Int) => x + y let h = g(n) return h(1)",
    "let f = (p: Point) => p.x + n return f({ x: n, y: 2 })",
])
def test_native_ir_lowers_an_arrow_in_a_provide_method(lower_to_ir, body):
    """Issue #1844: `cir_expr` had no `Arrow` arm, so a provide method that
    binds an arrow failed, and a failed method drops the WHOLE component
    `body`. The reference writes `{kind: arrow, params, captures, body}` with
    no signature keys, since a component-position arrow is never checked."""
    source = ("type Point = { x: Int, y: Int } "
              "service Math { fn go(n: Int) -> Int } "
              f"component C provides math: Math {{ provide math {{ fn go(n: Int) {{ {body} }} }} }}")
    native = json.loads(lower_to_ir(source))["components"][0]
    reference = compile_source(source)["components"][0]
    assert "body" in native
    assert native["body"] == reference["body"]


def test_native_ir_refuses_an_arrow_where_a_handle_could_be_captured(lower_to_ir):
    """The B1 capture rule refuses an arrow that captures a resource-typed
    value. The native producer does not track handle types, so in a program
    that declares an `acquire` extern it keeps withholding the body rather
    than lowering an arrow the reference might refuse."""
    source = ("extern acquire fn open_sink(name: Str) -> SinkHandle\n"
              "  undo close_sink(result)\n  = @py { return name }\n"
              "extern pure fn close_sink(h: SinkHandle) -> Str = @py { return \"\" }\n"
              "service Math { fn go(n: Int) -> Int } "
              "component C provides math: Math { provide math { "
              "fn go(n: Int) { let g = (x: Int) => x + 1 return g(n) } } }")
    assert "body" in compile_source(source)["components"][0]
    assert "body" not in json.loads(lower_to_ir(source))["components"][0]


@pytest.mark.parametrize("declared,ret,body", [
    ("Int", "Float", "= n"),
    ("Int", "Float", "{ return n + 1 }"),
    ("Int32", "Int", "= n"),
    # the returned value's type comes off a required service's operation
    ("Int", "Float", "{ return geo.xOf(n) }"),
    # no coercion, no marker
    ("Float", "Float", "= n"),
])
def test_native_ir_marks_provide_method_return_widening(lower_to_ir, declared, ret, body):
    """Issue #1894: the reference marks an `Int` returned where the operation
    declares `Float` (and an `Int32` where it declares `Int`) with
    `"widen": "<T>"` on the returned node (`_mark_widen`, issue #1838). The
    native producer wrote no marker."""
    source = ("service Geo { fn xOf(n: Int) -> Int } "
              f"service Matcher {{ fn wf(n: {declared}) -> {ret} }} "
              "component Matching requires geo: Geo provides mt: Matcher { "
              f"provide mt {{ fn wf(n) {body} }} }}")
    native = json.loads(lower_to_ir(source))["components"][0]
    reference = compile_source(source)["components"][0]
    assert "body" in native
    assert native["body"] == reference["body"]


@pytest.mark.parametrize("sig,method", [
    # `_safe_name` renames the discarded payload binder: `_` is a soft keyword
    ("fn m(s: Shape) -> Int", "fn m(s) = match s { Box(_) => 4, _ => 0 }"),
    ("fn m() -> Int", "fn m() = match geo.circle(1) { Box(p) => p.y, _ => 0 }"),
    # `geo.label(s)` types as the service declares it, so `.length` on its
    # `Str` field is the sized read
    ("fn m(s: Str) -> Int", "fn m(s) = geo.label(s).text.length"),
])
def test_native_ir_matches_provide_records_shapes(lower_to_ir, sig, method):
    """Issue #1845: two nodes of comp_provide_records differed from the
    reference: a `Box(_)` arm bound `_` where the reference binds `__`, and a
    `.length` read off a required service's returned record was not marked
    `sized_length`. A `match` scrutinee read off a service call still carries
    no `payload_type`: the reference types it without the services."""
    source = ("type Point = { x: Int, y: Int } "
              "type Label = { text: Str, size: Int } "
              "type Shape = Dot | Circle(Int) | Box(Point) "
              "service Geo { fn label(s: Str) -> Label fn circle(r: Int) -> Shape } "
              f"service S {{ {sig} }} "
              f"component C requires geo: Geo provides p: S {{ provide p {{ {method} }} }}")
    native = json.loads(lower_to_ir(source))["components"][0]
    reference = compile_source(source)["components"][0]
    assert "body" in native
    assert native["body"] == reference["body"]


@pytest.mark.parametrize("method", [
    "fn go(n) = [1, 2].map((x) => x + n).length",
    "fn go(n) { let ys = [n, 2].map((x) => x * 2) return n }",
    "fn go(n) = (n + 1).frob(2)",
    "fn go(n) = geo.pts(n).map((x) => x + 1).length",
])
def test_native_ir_withholds_a_value_method_call_the_reference_refuses(
        lower_to_ir, method):
    """Issue #1942 (after #1935): a non-builtin method on a stdlib value
    written in place is refused by the reference ("no builtin method `map` on
    `List[Int]`"), so the native producer, which no longer lowers the generic
    call on an in-place receiver, withholds the component `body` rather than
    writing IR for a program the reference refuses."""
    source = ("service Geo { fn pts(n: Int) -> List[Int] } "
              "service Math { fn go(n: Int) -> Int } "
              f"component C requires geo: Geo provides math: Math {{ provide math {{ {method} }} }}")
    with pytest.raises(RevlError) as excinfo:
        compile_source(source)
    assert excinfo.value.message.startswith("no builtin method `")
    assert "body" not in json.loads(lower_to_ir(source))["components"][0]


@pytest.mark.parametrize("returns,body", [
    ("Opt[Int]", "None"),
    ("Opt[Int]", "Some(1)"),
    ("Opt[Opt[Int]]", "Some(None)"),
    ("Result[Int, Str]", "Ok(1)"),
])
def test_native_ir_lowers_an_option_constructor_in_a_component(
        lower_to_ir, returns, body):
    """Issue #1818: a component-position `None` or `Some(x)` made `cir_expr`
    fail, and a failed method drops the WHOLE component `body`, so the native
    chain emitted the component with no provision. The reference writes a
    `var` node for a bare `None` and a `call` on the constructor's `var` for
    `Some(x)`. `Ok(1)` is the tagged case that already lowered, kept as the
    control."""
    source = (f"service S {{ fn w() -> {returns} }} "
              f"component C provides s: S {{ provide s {{ fn w() = {body} }} }}")
    native = json.loads(lower_to_ir(source))["components"][0]
    reference = compile_source(source)["components"][0]
    assert "body" in native
    assert native["body"] == reference["body"]


TRY_EXPR_DIR = ROOT / "tests" / "fixtures" / "try_expr"


@pytest.mark.parametrize("path", sorted(TRY_EXPR_DIR.glob("ok_*.rvl")),
                         ids=lambda p: p.stem)
def test_native_ir_desugars_try_byte_for_byte(lower_to_ir, path):
    """Issue #1900: `let x = try e` and `return try e` desugar to a `let`, an
    `if` over a two-arm match and two one-armed matches, with fresh `try_<k>`
    locals that skip every name the fn spells. The native producer writes the
    same steps and the same names."""
    src = path.read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    assert '"try_' in json.dumps(reference["functions"])
    assert native["functions"] == reference["functions"]


@pytest.mark.parametrize("rel", CORPUS)
def test_native_ir_matches_reference_services(lower_to_ir, rel):
    """The SERVICES table is byte-identical to the reference IR on every corpus
    document (the empty `{}` on function/type/extern-only documents included)."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    assert native["services"] == reference["services"]


@pytest.mark.parametrize("returns,qual", [
    ("Result[Untrusted[Str], Str]", "Untrusted"),
    ("Opt[Secret[Str]]", "Secret"),
    ("Result[Untrusted[Str], Secret[Str]]", "Untrusted"),
    ("Result[Secret[Str], Untrusted[Str]]", "Untrusted"),
    ("Secret[Result[Untrusted[Str], Str]]", "Secret"),
    ("Secret[Str]", "Secret"),
    ("Result[Str, Str]", None),
    ("Opt[(Secret[Str]) -> Int]", None),
    ("Trusted[Result[Untrusted[Str], Secret[Str]]]", None),
    ("Result[Untrusted[Str], (Secret[Str]) -> Int]", "Untrusted"),
])
def test_native_ir_stamps_a_nested_return_qualifier_like_the_reference(
        lower_to_ir, returns, qual):
    """Issue #3192: the services IR's `returns_qualifier` is read inside a
    container, so a unit compiled against the manifest mints the source. The
    native producer stamps the same value."""
    src = (f"service W {{ emission[web] fn get(u: Str) -> {returns} }}\n"
           "component C requires w: W { }\n")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    assert native["services"] == reference["services"]
    assert reference["services"]["W"]["methods"]["get"].get(
        "returns_qualifier") == qual
    # issue #3238: a return holding both stamps the full set beside the primary
    both = "Untrusted" in returns and "Secret" in returns \
        and "->" not in returns and not returns.startswith("Trusted")
    assert reference["services"]["W"]["methods"]["get"].get(
        "returns_qualifiers") == (["Untrusted", "Secret"] if both else None)


@pytest.mark.parametrize("rel", CORPUS)
def test_native_ir_matches_reference_component_headers(lower_to_ir, rel):
    """Each component's source/config/requires/provides header is byte-identical."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    assert _headers(native["components"]) == _headers(reference["components"])


@pytest.mark.parametrize("rel", CORPUS)
def test_native_ir_stamps_the_component_source(lower_to_ir_at, rel):
    """The per-component `source` key, which four census passes excluded.

    It was excluded as an "environment artifact the covered emitter surface
    never reads". Half of that is measurably true and half was never the
    reason. TRUE: its one reader, `backends/typescript/emit_temporal.py`, puts
    it in REFUSAL TEXT and falls back to `"<source>"`, so no emitted byte moves
    when it is absent. NOT the reason: `source` is `comp.source or filename`,
    and `lower_to_ir(src)` took a string and nothing else, so the producer could
    not have stamped the key whatever any emitter did with it.

    `lower_to_ir_at(src, filename)` supplies the one input that is not the
    source text, and the key is then byte-identical to the reference for the
    same filename — over the whole corpus, not a chosen document."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir_at(src, rel))
    reference = compile_source(src, rel)
    assert [c.get("source") for c in native["components"]] == \
           [c.get("source") for c in reference["components"]]
    assert [c["name"] for c in native["components"]] == \
           [c["name"] for c in reference["components"]]


def test_the_text_only_entries_agree_on_the_default_filename(lower_to_ir):
    """`lower_to_ir(src)` is the text-only entry on this side exactly as
    `compile_source(src)` is on the other, so they must agree on what a caller
    who named no file gets: `"<string>"`, `compile_source`'s own default. A
    producer that stamped something else here would look correct against every
    test that passes a filename and diverge on every one that does not."""
    src = ("service S { fn go() -> Int }\n"
           "component C provides s: S { provide s { fn go() = 1 } }\n")
    native = json.loads(lower_to_ir(src))
    assert [c["source"] for c in native["components"]] == \
           [c["source"] for c in compile_source(src)["components"]] == ["<string>"]


def test_no_native_ir_document_carries_a_manifest(lower_to_ir):
    """The `manifest` half of the same exclusion, pinned rather than assumed.

    `lower_to_ir` produces no `manifest` key at all, and the prior reading was
    that this is inert because no backend emitter reads one. That is measurably
    WRONG: `backends/wasm/emit.py` reads `manifest["templates"]` and passes
    `is_template=` into every `_ComponentEmitter`, so a component that is a
    spawn target emits a DIFFERENT module depending on the key. Eight documents
    in the tree carry a non-empty `templates`.

    Closing it needs the filename too — every `manifest["components"][i]` entry
    carries a `file` — plus the link order the reference derives in `_link`, so
    it is named here as an open gap rather than half-produced. A partial
    manifest is worse than none: a consumer reading `loadOrder` off one would
    get an empty list and no signal that the producer never had one.

    Item 391 went back and MEASURED what a complete one would take, over the
    528-document census corpus (`tools/gate_reference_census.py`'s directories);
    344 of those are reference-admitted and all 344 carry a manifest. Two things
    block it, and the first kills the feasibility note this docstring used to
    carry.

    1. `templates` is NOT separable. It reads as the easy shape — it is the one
       any emitter actually consumes, and the spawn targets are already
       collected — but the 8 documents that carry a non-empty `templates` are
       EXACTLY the 8 that carry `instances`, as sets, with neither difference
       non-empty. `instances` is `_check_spawn_attenuation`'s per-instance
       attenuation chain: a fold of structured `(T, P)` capabilities through
       `cap_order.covers` with the key-to-token bridge and `config.` symbol
       substitution. That is the cone/ceiling algebra this gate does not have,
       and the gate census still records its absence as the two standing
       `false-admit/G4` entries. So on every document where `templates` would
       change an emitted byte, producing it alone IS the partial manifest this
       test refuses.

    2. `loadOrder` would be WRONG, not merely incomplete. `ir_component` emits
       `name`/`source`/`config`/`requires`/`provides`/`body` and nothing else —
       no `isolate`, `intercept`, `routes` or `boot`. Those are not only
       conditional entry keys: `_link` partitions the provider table by
       `(key, realm)` with the realm read off `isolate`, and a `realms(...)`
       route contributes one graph edge per leg, so the Kahn order is computed
       over a different graph on any document that isolates or routes.
       Measured over the same 344: isolate on 28 documents, intercept on 7,
       routes on 5, boot on 1, templates/instances on 8 — 40 distinct documents
       needing a shape the native component IR does not carry. A manifest built
       from `{name, file, inject, provides}` plus a plain Kahn pass would be
       byte-identical on the other 304 and silently wrong on those 40.

    The producible order is therefore: the four missing component-header shapes
    first, then the attenuation algebra, then this key — not this key first.

    This fails the moment the key appears, which is the point — the next pass
    that produces it has to come here and say what it produces."""
    for rel in COMPONENT_DOCS:
        native = json.loads(lower_to_ir((CORPUS_DIR / rel).read_text(encoding="utf-8")))
        assert "manifest" not in native, rel


# issue #3513: an `assert` over a `&&` chain is one step per operand, in a
# plain test body, a fn body and a lifecycle body alike. Each step keeps the
# statement's line and its whole text on one line, and adds its own operand.
ASSERT_CHAIN_SRC = """service Ping { fn ping() -> Int }
component P provides p: Ping {
  provide p { fn ping() = 1 }
}
fn one() -> Int { return 1 }
fn check(n: Int) {
  assert n == 1 && n < 2
}
test "plain" {
  let n = one()
  let ok = n == 1
  assert (ok && n == 1) &&
    n < 2
  assert n ==
    1
  check(n)
}
lifecycle test "probe" {
  load P
  let n = call p.ping()
  assert n > 0 && n == 1 &&
    n < 2
  assert n ==
    1
}
"""


def test_native_ir_splits_an_assert_chain_like_the_reference(lower_to_ir):
    native = json.loads(lower_to_ir(ASSERT_CHAIN_SRC))
    reference = compile_source(ASSERT_CHAIN_SRC)
    plain, probe = reference["tests"]
    sites = [[(s["line"], s["source"], s.get("operand"))
              for s in body if s["step"] == "assert"]
             for body in (plain["body"], probe["body"])]
    assert sites == [
        [(12, "(ok && n == 1) && n < 2", "ok"),
         (12, "(ok && n == 1) && n < 2", "n == 1"),
         (12, "(ok && n == 1) && n < 2", "n < 2"),
         (14, "n == 1", None)],
        [(21, "n > 0 && n == 1 && n < 2", "n > 0"),
         (21, "n > 0 && n == 1 && n < 2", "n == 1"),
         (21, "n > 0 && n == 1 && n < 2", "n < 2"),
         (23, "n == 1", None)]]
    assert native["tests"] == reference["tests"]
    assert native["functions"] == reference["functions"]


def _without_assert_sites(value):
    """Strip the reference-only `assert` source metadata (issue #3499).

    The reference emitter reads `file`/`line`/`source` off an assert step to
    name the author's line. The native/selfhost producer has no source spans,
    so the parity claim below is over the lowered semantics both sides share.
    """
    if isinstance(value, dict):
        if value.get("step") == "assert":
            return {k: _without_assert_sites(v) for k, v in value.items()
                    if k not in ("file", "line", "source")}
        return {k: _without_assert_sites(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_assert_sites(v) for v in value]
    return value


@pytest.mark.parametrize("rel", CORPUS)
def test_native_ir_matches_reference_bodies_where_covered(lower_to_ir, rel):
    """Where the native producer emits a component `body` (item 242: the FULL
    typed component/method expression spine), it is byte-identical to the
    reference body."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    ref_by_name = {c["name"]: c for c in reference["components"]}
    covered = 0
    for comp in native["components"]:
        if "body" in comp:
            covered += 1
            assert (_without_assert_sites(comp["body"])
                    == _without_assert_sites(ref_by_name[comp["name"]]["body"])), comp["name"]
    if rel == "services_basic.rvl":
        # the capstone-intersection document: both its components carry a body
        assert covered == 2


@pytest.mark.parametrize("rel", COMPONENT_DOCS)
def test_component_docs_emit_full_body(lower_to_ir, rel):
    """Item 242 — every component in the covered corpus now carries a `body`,
    byte-identical to the reference (not merely the simple-component slice): the
    activation/method spine (let-effect, effect, emit/compensate sagas, if+fail
    guards, timers, provide-method bodies) is complete."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    ref_by_name = {c["name"]: c for c in reference["components"]}
    assert native["components"], rel
    for comp in native["components"]:
        assert "body" in comp, f"{rel}:{comp['name']} lost its body"
        assert comp["body"] == ref_by_name[comp["name"]]["body"], comp["name"]


@pytest.mark.parametrize("rel", CORPUS_EXTERN_AWARE)
def test_native_ir_matches_reference_externs(lower_to_ir, rel):
    """The `externs` section (item 241) — each extern's class/params/returns and
    the verbatim `@backend` bodies (from the lexer's `hostbody` token) — is byte-
    identical to the reference IR on every corpus document (absent together on
    the extern-free documents)."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    assert native.get("externs") == reference.get("externs")


def test_native_component_and_extern_ir_is_emitter_ready(lower_to_ir):
    """End-to-end: the reference python emitter applied to the NATIVE IR produces
    the SAME bytes as applied to the reference IR, for every component document
    AND the externs document — the native component/method body and externs IR is
    emitter-ready, the completion proof for component programs (item 230)."""
    refemit = _reference_emit()
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        for rel in COMPONENT_DOCS + EXTERN_DOCS:
            src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
            reference_ir = compile_source(src)
            native_ir = json.loads(lower_to_ir(src))
            assert refemit.emit(native_ir) == refemit.emit(reference_ir), rel
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]


@pytest.mark.parametrize("rel", CORPUS_UNIQUE_AWARE)
def test_native_ir_matches_reference_functions(lower_to_ir, rel):
    """The `functions` section — every module `fn` with its full lowered body
    (statements + the typed-expression tree) — is byte-identical to the
    reference IR on every corpus document (absent together on the component-only
    documents)."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    assert (_without_assert_sites(native.get("functions"))
            == _without_assert_sites(reference.get("functions")))


@pytest.mark.parametrize("rel", CORPUS)
def test_native_ir_matches_reference_types(lower_to_ir, rel):
    """The `types` section — user record/variant declarations — is byte-
    identical to the reference IR on every corpus document."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    assert native.get("types") == reference.get("types")


def test_native_function_ir_is_emitter_ready(lower_to_ir):
    """End-to-end: the reference python emitter applied to the NATIVE IR
    produces the SAME bytes as applied to the reference IR, for every function
    document — the native `functions`/`types` IR is emitter-ready."""
    refemit = _reference_emit()
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        for rel in FUNCTION_EMIT_READY_DOCS:
            src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
            reference_ir = compile_source(src)
            native_ir = json.loads(lower_to_ir(src))
            assert refemit.emit(native_ir) == refemit.emit(reference_ir), rel
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]


@pytest.mark.parametrize("rel", CORPUS)
def test_native_ir_version(lower_to_ir, rel):
    """`ir_version` matches the reference, except the one body-builtin document
    the header producer cannot see (it under-approximates to 1)."""
    src = (CORPUS_DIR / rel).read_text(encoding="utf-8")
    native = json.loads(lower_to_ir(src))
    reference = compile_source(src)
    if rel in VERSION_BODY_DEPENDENT:
        assert native["ir_version"] == 1 and reference["ir_version"] == 3
    else:
        assert native["ir_version"] == reference["ir_version"]


_STORE = "service Store { fn open(k: Str) -> Int fn close(h: Int) }\n"
_CALC = "service Calc { fn score(n: Int) -> Int }\n"


@pytest.mark.parametrize("source, version", [
    # an `if` inside a provide method is not one of the component's own
    # statements, so it leaves the document at 1
    (_CALC + "component A provides calc: Calc {\n  provide calc {\n"
     "    fn score(n) {\n      if (n > 1) { return 1 }\n      return 0\n"
     "    }\n  }\n}\n", 1),
    # a component-body `if` guarding a `fail` is
    (_STORE + "component G requires store: Store {\n"
     "  if (1 > 0) { fail \"no\" }\n}\n", 3),
    # an effect block with pure setup is, and one with only its acquisition
    # is not
    (_STORE + "component S requires store: Store {\n  let h = effect {\n"
     "    let k = \"a\"\n    store.open(k)\n  } undo store.close(h)\n}\n", 3),
    (_STORE + "component S requires store: Store {\n  let h = effect {\n"
     "    store.open(\"a\")\n  } undo store.close(h)\n}\n", 1),
])
def test_native_ir_version_reads_the_components_own_statements(
        lower_to_ir, source, version):
    """`uses_components_2` reads `comp.body`: an `if` or `fail` statement, or
    an effect with setup, raises the document to 3. The native producer
    scanned the whole component span for the words `if` and `fail`, so a
    provide method's `if` raised it too (method_control_flow.rvl) and an
    effect block's setup did not."""
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert reference["ir_version"] == version
    assert native["ir_version"] == version
    assert native["components"] == reference["components"]


@pytest.mark.parametrize("block, version", [
    # pure setup before the acquisition: the step carries `setup`, and the
    # setup's `k` leaves the scope, so the later `let k` keeps its name
    ("  effect {\n    var k = \"a\"\n"
     "    if (true) { k = \"b\" } else { k = \"c\" }\n"
     "    store.open(k)\n  } undo store.close(0)\n"
     "  let k = effect store.open(\"k\") undo store.close(k)\n", 3),
    # the acquisition alone: no `setup` key, and the document stays at 1
    ("  effect {\n    store.open(\"a\")\n  } undo store.close(0)\n", 1),
], ids=["setup", "no-setup"])
def test_native_ir_lowers_an_unbound_effect_block(lower_to_ir, block, version):
    """A component-body `effect { … } undo …` with no binder lowers to the
    reference's `effect` step (`_lower_component`'s `EffectStmt` arm): the
    block's tail is the acquisition and its statements are the `setup`. The
    native producer read only the plain `effect <acq>` spelling and withheld
    the whole body."""
    source = (_STORE + "component S requires store: Store {\n" + block + "}\n")
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    step = reference["components"][0]["body"][0]
    assert step["step"] == "effect"
    assert ("setup" in step) == (version == 3)
    assert reference["ir_version"] == version
    assert native["ir_version"] == version
    assert native["components"] == reference["components"]


_PUT_W = ("type E = { code: Str }\n"
          "extern pure fn unput(k: Str) -> Unit = @py {\n    return\n}\n"
          "extern witnessed[store] fn put_w(k: Str) -> Result[Str, E]\n"
          "  undo unput(result) = @py {\n    return Ok(k)\n}\n")


@pytest.mark.parametrize("source, version", [
    (_STORE + "component S requires store: Store {\n"
     "  verified effect store.open(\"a\") undo store.close(0)\n}\n", 1),
    (_STORE + "component S requires store: Store {\n"
     "  let h = verified effect store.open(\"a\") undo store.close(h)\n}\n", 1),
    # the block's setup raises the document to 3, as for an unmarked block
    (_STORE + "component S requires store: Store {\n  verified effect {\n"
     "    let k = \"a\"\n    store.open(k)\n  } undo store.close(0)\n}\n", 3),
    (_STORE + "component S requires store: Store {\n  let h = verified effect {\n"
     "    let k = \"a\"\n    store.open(k)\n  } undo store.close(h)\n}\n", 3),
    # a witnessed acquisition registers its own inverse: no `undo`, no `inverse`
    (_PUT_W + "component C {\n  verified effect put_w(\"a\")\n}\n", 3),
    ("component Worker {\n}\ncomponent Boss {\n"
     "  let w = verified effect spawn Worker undo w.dispose()\n}\n", 3),
], ids=["plain", "plain-bound", "block", "block-bound", "witnessed", "spawn"])
def test_native_ir_lowers_a_verified_component_effect(lower_to_ir, source, version):
    """A component-body `verified effect …`, bound or not, plain or block,
    lowers to the reference's effect step with `"verified": true` after its
    `bind` and `setup` and before its `inverse` (`_lower_component`'s
    `LetEffect` and `EffectStmt` arms). The native producer had no arm for
    the marker and withheld the whole body."""
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert reference["components"][-1]["body"][0]["verified"] is True
    assert reference["ir_version"] == version
    assert native["ir_version"] == version
    assert native["components"] == reference["components"]


def test_native_ir_lowers_a_verified_witnessed_method_effect(lower_to_ir):
    """A provide method's witnessed `verified effect` lowers to the reference's
    `effect` step with `"verified": true` and no `undo` (the method loop's
    `EffectStmt` arm). The native method reader had no arm for the marker and
    withheld the component's body."""
    source = (_PUT_W + "service W { emission fn put(k: Str) }\n"
              "component C provides w: W {\n  provide w { fn put(k) {\n"
              "      verified effect put_w(k)\n  } }\n}\n")
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    step = reference["components"][0]["body"][0]["methods"][0]["body"][0]
    assert step["verified"] is True and "undo" not in step
    assert native["components"] == reference["components"]


_ASYNC_STORE = ("service Store {\n  fn read(key: Str) -> Int\n"
                "  async fn open(key: Str) -> Int\n}\n")


@pytest.mark.parametrize("stmt", [
    "effect await store.open(\"a\") undo store.read(\"a\")",
    "let v = effect await store.open(\"a\") undo store.read(\"a\")",
    "verified effect await store.open(\"a\") undo store.read(\"a\")",
    "let v = verified effect await store.open(\"a\") undo store.read(\"a\")",
], ids=["plain", "plain-bound", "verified", "verified-bound"])
def test_native_ir_orders_async_before_inverse(lower_to_ir, stmt):
    """An awaited activation effect writes `async` ahead of `inverse`, as the
    reference's `_admit_effect_async` runs before the site's inverse judgment.
    The native producer spliced `async` last, after `inverse`."""
    source = (_ASYNC_STORE + "component C requires store: Store {\n  "
              + stmt + "\n}\n")
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    keys = list(reference["components"][0]["body"][0])
    assert keys.index("async") < keys.index("inverse")
    assert list(native["components"][0]["body"][0]) == keys
    assert native["components"] == reference["components"]


_SOCK = ("type Sock = { fd: Int }\n"
         "extern pure fn close_sock(h: Sock) = @py { return None }\n"
         "extern acquire fn open_sock() -> Sock undo close_sock(result)"
         " = @py { return {\"fd\": 1} }\n")
_FS = "service FS {\n  emission fn write(p: Str)\n}\n"


@pytest.mark.parametrize("header, stmt", [
    (_PUT_W, "let r = effect put_w(\"a\")"),
    (_PUT_W, "let r = verified effect put_w(\"a\")"),
    (_SOCK, "let s = effect shared open_sock() undo close_sock(s)"),
    (_SOCK, "let s = verified effect shared open_sock() undo close_sock(s)"),
    ("", "let src = effect Stream.source() replay(4) undo src.close()"),
    ("", "let src = verified effect Stream.source() replay(from: \"orders\")"
         " undo src.close()"),
    ("", "let l = effect lease fs.write(path=\"/tmp\") ttl 10m uses 3"
         " undo l.revoke()"),
    (_FS, "let l = effect lease fs.write(path=\"/tmp/\") uses 2 undo l.revoke()"),
], ids=["witnessed", "verified-witnessed", "shared", "verified-shared",
        "replay-count", "verified-replay-cursor", "lease", "lease-on-key"])
def test_native_ir_lowers_bound_effect_qualifiers(lower_to_ir, header, stmt):
    """A bound activation effect with no `undo` (a witnessed acquisition), the
    `shared` ownership marker, a stream source's `replay(...)` declaration and a
    capability lease each lower to the reference's `let-effect` step, keys in
    the reference's order. The native producer withheld the component's body
    for every one of them."""
    reqs = " requires fs: FS" if header == _FS else ""
    source = header + "component C" + reqs + " {\n  " + stmt + "\n}\n"
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert native["ir_version"] == reference["ir_version"]
    step = reference["components"][0]["body"][0]
    assert list(native["components"][0]["body"][0]) == list(step)
    # dict equality ignores key order; the serialized form does not
    assert json.dumps(native["components"]) == json.dumps(reference["components"])


@pytest.mark.parametrize("header, stmt", [
    (_PUT_W, "let r = effect shared put_w(\"a\")"),
    ("", "let s = effect shared Stream.source() undo s.close()"),
], ids=["witnessed", "host"])
def test_native_ir_refuses_shared_without_a_resource_handle(lower_to_ir, header, stmt):
    """`effect shared` counts the holders of a resource handle, so an
    acquisition that yields none is refused (G7) with the reference's message,
    and the component's body is withheld rather than lowered with a `mode`."""
    source = header + "component C {\n  " + stmt + "\n}\n"
    with pytest.raises(RevlError) as err:
        compile_source(source)
    assert err.value.code == "G7"
    native = json.loads(lower_to_ir(source))
    assert err.value.message in native["components"][0]["unlowered"]


def test_native_ir_is_emitter_ready(lower_to_ir):
    """The strongest proof: the reference python emitter applied to the NATIVE IR
    produces the SAME bytes as applied to the reference IR (services_basic) — the
    native IR is emitter-ready end to end."""
    refemit = _reference_emit()
    stub = types.ModuleType("runtime")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)
    had = "runtime" in sys.modules
    previous = sys.modules.get("runtime")
    sys.modules["runtime"] = stub
    try:
        src = (CORPUS_DIR / "services_basic.rvl").read_text(encoding="utf-8")
        reference_ir = compile_source(src)
        native_ir = json.loads(lower_to_ir(src))
        from_reference = refemit.emit(reference_ir)
        from_native = refemit.emit(native_ir)
    finally:
        if had:
            sys.modules["runtime"] = previous
        else:
            del sys.modules["runtime"]
    assert from_native == from_reference


# ======================================================== item 391, next tranche
#
# Each of the six below is a shape the self-host frontend did not lower, found by
# running BOTH frontends over every single-file `.rvl` in the tree (563 of them,
# against the 41 this oracle globs) and diffing the `functions`/`types`/`externs`
# projection. The document that pins each one enters `emit_py_corpus/`, so it
# joins every globbed projection here automatically — which is the half that
# stops the regression, and the reason these hid as long as they did.

def test_native_ir_lowers_a_generic_module_fn(lower_to_ir):
    """`fn name[T](…)` — a declaration the reference accepts and the self-host
    dropped out of `functions` entirely.

    Every declaration reader assumed the parameter list opened two tokens after
    the `fn` keyword, so a type-parameter list walked the parameter reader into
    `[T, U]`. Type parameters are ERASED: a generic declaration must lower to
    exactly the shape its monomorphic neighbour does."""
    source = (
        "pub fn identity[T](x: T) -> T { return x }\n"
        "pub fn identity_int(x: Int) -> Int { return x }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert [fn["name"] for fn in reference] == ["identity", "identity_int"]
    assert reference[0]["params"] == [{"name": "x", "type": "T"}]
    assert native == reference


def _arrows(node, acc):
    """Every ``{"kind": "arrow"}`` node in a lowered IR fragment, in document
    order. The arrow under test is nested in a `fn` body, not at the top level."""
    if isinstance(node, dict):
        if node.get("kind") == "arrow":
            acc.append(node)
        for value in node.values():
            _arrows(value, acc)
    elif isinstance(node, list):
        for value in node:
            _arrows(value, acc)
    return acc


def test_native_ir_renames_a_predeclared_arrow_parameter_in_the_signature(
        lower_to_ir):
    """issue #1633, the arrow half of the `fn` case below: the same rename, one
    level up. An ARROW parameter that shadows a host-predeclared name must be
    renamed in the arrow's SIGNATURE, not only in the body that reads it.

    ``lir_arrow_at`` wrote the author's spelling into the closure's ``params``
    while the body went through ``lir_expr``'s in-scope `var` arm, which renames
    the emitted reference. So ``(len: Int) => len + 1`` lowered to a closure whose
    signature said `len` and whose body read `len_` — a binder and a use that
    disagree, which does not build in any tier. The reference frontend renames
    both, so the two halves agree; the native producer does now too.
    """
    source = ("fn g(f: (Int) -> Int) -> Int { return f(1) }\n"
              "fn main() -> Int { return g((len: Int) => len + 1) }\n")
    reference = _arrows(compile_source(source)["functions"], [])[0]
    native = _arrows(json.loads(lower_to_ir(source))["functions"], [])[0]

    assert reference["params"] == ["len_"]
    assert native["params"] == ["len_"]
    assert native["body"]["left"] == {"kind": "var", "name": "len_"}
    assert native == reference


def test_native_ir_renames_a_predeclared_parameter_in_the_signature(lower_to_ir):
    """issue #1633: a parameter that shadows a host-predeclared name is renamed
    in the SIGNATURE, not only in the body.

    The reference frontend renames a predeclared-shadowing binder wherever it
    introduces it, so a `fn` taking `len` declares `len_` and reads `len_`.
    ``lir_expr``'s in-scope `var` arm already renamed the BODY reference, but the
    parameter list was built by ``ir_params_json``, which writes the source
    spelling verbatim. The two halves then disagreed — the signature declared
    `len` while the body read `len_` — and the emitted Go did not build.
    """
    source = "fn f(len: Int, error: Int) -> Int { return len + error }\n"
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]

    assert [p["name"] for p in reference[0]["params"]] == ["len_", "error"]
    assert native == reference


def test_native_ir_reads_a_variant_declared_over_several_lines(lower_to_ir):
    """A `type` declaration is not bounded by its first line.

    A case below the first line never entered the case table, so a bare nullary
    constructor lowered as a `var` — a reference to a binding that does not
    exist — rather than an `adt` node. `stdlib/a2a.rvl` and `stdlib/http.rvl`
    both declare their variants this way."""
    source = (
        "pub type Phase =\n"
        "    Queued\n"
        "  | Finished(Int)\n"
        "pub fn start() -> Phase { return Queued }\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    started = reference["functions"][0]["body"][0]["expr"]
    assert started == {"kind": "adt", "type": "Phase", "case": "Queued", "args": []}
    assert native["functions"] == reference["functions"]
    assert native["types"] == reference["types"]


def test_a_type_declaration_span_stops_at_the_pub_that_follows_it(lower_to_ir):
    """`pub` is not a declaration head, but it IS the first token of the next
    declaration.

    A span that only stops at heads runs one token past it, and hands the next
    reader a `fn` whose visibility prefix has already been eaten — an exported
    function lowered as private. Same shape as the extern-neighbour divergence,
    reached from the other side."""
    source = (
        "pub type Phase =\n"
        "    Queued\n"
        "  | Running\n"
        "pub fn start() -> Phase { return Queued }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["public"] is True
    assert native == reference


def test_native_ir_lowers_an_else_if_chain(lower_to_ir):
    """`else if` nests the trailing `if` as the sole step of the else list.

    The reader recognised `else {` and nothing else, so the chain lowered as a
    bare `if` with an empty else AND stopped the enclosing block — the cursor
    came to rest on the word `else`, which is not a statement, so the branches
    below the first and every statement AFTER the chain went together."""
    source = (
        "pub fn grade(n: Int) -> Str {\n"
        "  var out = \"?\"\n"
        "  if (n >= 90) { out = \"A\" } else if (n >= 80) { out = \"B\" } else { out = \"C\" }\n"
        "  out = out.concat(\"!\")\n"
        "  return out\n"
        "}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    body = reference[0]["body"]
    assert [step["step"] for step in body] == ["let", "if", "assign", "return"]
    assert body[1]["else"][0]["step"] == "if"
    assert native == reference


def test_native_ir_lists_the_mutable_names_an_arrow_captures(lower_to_ir):
    """`captures` is a VALUE, not an annotation that may be withheld.

    It is the list of mutable names the arrow snapshots at creation time, and
    every emitter binds them by value there — python, typescript and go would
    otherwise close over the enclosing local by reference and see a later write.
    The self-host wrote `[]` on every arrow, so this is the one entry in the
    projection a backend could act on and get a different answer from the
    reference's. The immutable neighbour is the control: it must stay empty."""
    source = (
        "pub fn snapshot() -> Int {\n"
        "  var n = 1\n"
        "  let f = x => x + n\n"
        "  n += 10\n"
        "  return f(5)\n"
        "}\n"
        "pub fn no_capture(base: Int) -> Int { let g = x => x + base  return g(5) }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][1]["value"]["captures"] == ["n"]
    assert reference[1]["body"][0]["value"]["captures"] == []
    assert native == reference


def test_native_ir_resolves_an_arrows_signature_from_its_position(lower_to_ir):
    """`param_types`/`returns` on an arrow that annotates nothing.

    A zero-parameter arrow declares no parameter type, so the "every declared
    type is known" condition is vacuously met and both keys go in — the
    self-host asked for at least one annotated parameter and so withheld them
    from every `() => …`. An arrow ARGUMENT gets its signature from the
    parameter it is checked against, which is the only place `Int` is written."""
    source = (
        "fn apply(f: (Int) -> Int, x: Int) -> Int { return f(x) }\n"
        "pub fn maker(s: Str) -> () -> Int { return () => s.length() }\n"
        "pub fn doubled(x: Int) -> Int { return apply(v => v * 2, x) }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    made = reference[1]["body"][0]["expr"]
    assert made["param_types"] == [] and made["returns"] == "Int"
    assert reference[2]["body"][0]["expr"]["args"][0]["param_types"] == ["Int"]
    assert native == reference


def test_native_ir_colours_an_arrow_argument_async(lower_to_ir):
    """The value-position half of the colour item 391 stamps on a fn entry.

    `y => host_get(y)` says nothing about its own signature: the colour comes
    from the `(Str) -> Async[Str]` parameter it is checked against, which is
    also why it may never be self-declared (rule C2 — the flag is a certificate
    that a declaration promised to await this arrow). The uncoloured neighbour
    carries the resolved signature and no stamp."""
    source = (
        "extern emission async fn host_get(path: Str) -> Str = @py { return path }\n"
        "fn drive(cb: (Str) -> Async[Str], path: Str) -> Str { return cb(path) }\n"
        "fn run(cb: (Str) -> Int, s: Str) -> Int { return cb(s) }\n"
        "pub fn fetch(path: Str) -> Str { return drive(y => host_get(y), path) }\n"
        "pub fn measure(s: Str) -> Int { return run(y => y.length(), s) }\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    coloured = reference[2]["body"][0]["expr"]["args"][0]
    plain = reference[3]["body"][0]["expr"]["args"][0]
    assert coloured["async"] is True and coloured["returns"] == "Async[Str]"
    assert "async" not in plain and plain["returns"] == "Int"
    assert native == reference


# ================================================== item 391, the third tranche
#
# Measured the way the last two were: both frontends run over every single-file
# `.rvl` in the tree and their `functions`/`types`/`externs` projections diffed.
# 18 divergent before, 5 after, over 1015 documents (689 -> 702 byte-identical;
# no document moved the other way). Six documents enter the globbed corpus above,
# each failing against the unported lowering and each carrying its own negative
# controls, because a glob is what stops these coming back.


def test_native_ir_lowers_a_typed_event_declaration(lower_to_ir):
    """Item 130 §6 / item 391 — `event N(key: f) { fields }` IS a record with a
    contract, so the reference parser appends an ordinary record `TypeDecl`
    beside the `EventDecl` and the `types` section carries the same entry a
    `type` spelling would.

    `event` lexes as an `ident`, and every self-host top-level walker refuses a
    non-keyword head, so the gate answered `BAD|unexpected token at top level` —
    a FALSE REFUSAL of a program the reference compiles — and `lower_to_ir`
    dropped the record out of `types` entirely. The head is recognised on exactly
    the three tokens the reference recognises it on (`event IDENT (` /
    `event IDENT {`), so a parameter or record field named `event` is untouched;
    `tests/fixtures/emit_py_corpus/events.rvl` holds both halves."""
    source = (
        "event OrderPlaced(key: order_id) { order_id: Str, quantity: Int }\n"
        "fn line_total(o: OrderPlaced, unit: Int) -> Int { return o.quantity * unit }\n"
        "fn describe(event: Str) -> Str { return event }\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert reference["types"] == {
        "OrderPlaced": {"params": [], "kind": "record",
                        "fields": {"order_id": "Str", "quantity": "Int"}}}
    assert native["types"] == reference["types"]
    # the event's fields reach the nominal field table too, which is what stamps
    # `operands` on arithmetic over one of them
    assert reference["functions"][0]["body"][0]["expr"]["operands"] == "Int"
    assert native["functions"] == reference["functions"]


def test_native_ir_reads_a_braceless_statement_body(lower_to_ir):
    """Item 391 — the reference reads an `if`/`while`/`for` body as
    `self.block() if self.at("{") else [self.fn_stmt()]`.

    This reader demanded the brace, so a braceless `if (c) return x` was not a
    statement it recognised: `lir_stmts` stopped there and the WHOLE enclosing
    body lowered as `[]` — every statement, not only the conditional."""
    source = (
        "fn guarded(n: Int) -> Int {\n"
        "  if (n < 0) return 0 - n\n"
        "  return n\n"
        "}\n"
        "fn summed(xs: List[Int]) -> Int {\n"
        "  var t = 0\n"
        "  for (x of xs) t += x\n"
        "  return t\n"
        "}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][0]["step"] == "if"
    assert reference[0]["body"][0]["then"][0]["step"] == "return"
    assert len(reference[0]["body"]) == 2
    assert native == reference


def test_native_ir_lowers_a_record_update_written_as_an_rvalue(lower_to_ir):
    """Item 391 / item 445 — the token-level record-update as an RVALUE.

    The shared parser's expression grammar carries no node for `{ base | f = e }`,
    so the statement reader recognised it only after `let`/`var`: an `assign` or a
    `return` holding one failed to read and took the rest of its block with it.
    The ownership scan reads the same shape, so a self-rebinding spread carries
    the `unique` marker a `push` write already did; an update over ANOTHER name
    is not a self-rebind and carries none."""
    source = (
        "type Pt = { x: Int, y: Int }\n"
        "fn swapped(n: Int) -> Pt {\n"
        "  var p = { x: 1, y: 2 }\n"
        "  var i = 0\n"
        "  while (i < n) {\n"
        "    p = { p | x = p.y, y = p.x }\n"
        "    i = i + 1\n"
        "  }\n"
        "  return p\n"
        "}\n"
        "fn shifted(p: Pt, d: Int) -> Pt { return { p | x = p.x + d } }\n"
        "fn restated(p: Pt, q: Pt) -> Pt {\n"
        "  var r = p\n"
        "  r = { q | x = q.x + 1 }\n"
        "  return r\n"
        "}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    write = reference[0]["body"][2]["body"][0]
    assert write["step"] == "assign" and write["unique"] is True
    assert write["value"]["kind"] == "record_update"
    assert reference[1]["body"][0]["expr"]["kind"] == "record_update"
    assert "unique" not in reference[2]["body"][1]
    assert native == reference


def test_native_ir_reads_a_keyword_in_record_field_position(lower_to_ir):
    """Items 158/237/391 — a field name is always followed by `:` / `=` /
    end-of-access, so no keyword reading is grammatically possible there and the
    reference broadens the plain `ident` with the contextual cordis-domain nouns
    plus the component-grammar ones (`_record_key_name`).

    The self-host expression parser read only `ident`, so a record literal, a
    `.field` read, a record-update clause and a record TYPE's field list all
    failed on a field named `config` — silently, because a failed statement
    lowers to nothing rather than to a diagnostic."""
    source = (
        "type Envelope = { config: Int, plain: Int }\n"
        "fn built(n: Int) -> Envelope { return { config: n, plain: n } }\n"
        "fn summed(e: Envelope) -> Int { return e.config + e.plain }\n"
        "fn bumped(e: Envelope) -> Envelope { return { e | config = e.config + 1 } }\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert reference["types"]["Envelope"]["fields"] == {"config": "Int", "plain": "Int"}
    assert reference["functions"][1]["body"][0]["expr"]["operands"] == "Int"
    assert native["types"] == reference["types"]
    assert native["functions"] == reference["functions"]


def test_a_type_declaration_span_is_stepped_over_by_every_walker(lower_to_ir):
    """Item 391 — the same `type_decl_end` span #1025 gave `p_top`, for the
    walkers it did not reach.

    `ir_walk`, `fns_walk` and `externs_walk` each stepped a `type` to the end of
    its first LINE, so a record written one field per line left the cursor INSIDE
    the body — where a field named with a keyword is a top-level declaration head.
    `type Envelope = {` followed by `component: Int,` on its own line minted a
    component named `":"` in the IR."""
    source = (
        "type Envelope = {\n"
        "  component: Int,\n"
        "  plain: Int,\n"
        "}\n"
        "fn plain_of(e: Envelope) -> Int { return e.plain }\n"
    )
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert reference["components"] == []
    assert native["components"] == reference["components"]
    assert native["types"] == reference["types"]
    assert native["functions"] == reference["functions"]


def test_native_ir_lowers_a_destructuring_let(lower_to_ir):
    """Item 391 — `let { a, b } = r` / `var [head, ...rest] = xs` lower to ONE
    `let_pattern` step (lower.py `_lower_let_pattern_stmt`).

    The statement reader read the token after `let` as the bound NAME, found `{`
    where it wanted `=`, and gave up on the whole enclosing block. The bound names
    carry their types too — a record pattern's from the record's field table, a
    list pattern's element names from the list's argument and its `...rest` from
    the whole list type — which is what stamps `operands` on arithmetic over
    them."""
    source = (
        "type Pair = { left: Int, right: Int }\n"
        "fn split(p: Pair) -> Int {\n"
        "  let { left, right } = p\n"
        "  return left * 10 + right\n"
        "}\n"
        "fn tailed(xs: List[Int]) -> Int {\n"
        "  var [head, ...rest] = xs\n"
        "  head = 7\n"
        "  return head + rest[0]\n"
        "}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][0] == {
        "step": "let_pattern", "pattern": "record",
        "names": ["left", "right"],
        "value": {"kind": "var", "name": "p"}, "mutable": False}
    assert reference[1]["body"][0]["pattern"] == "list"
    assert reference[1]["body"][0]["rest"] == "rest"
    assert reference[0]["body"][1]["expr"]["operands"] == "Int"
    assert native == reference


def test_native_ir_reads_a_block_bodied_if_in_value_position(lower_to_ir):
    """Item 196 / item 391 — `if (c) { a } else { b }` in EXPRESSION position is
    the ternary's block-bodied twin and lowers to the very same `if` node, so it
    sits under a `.field`, a subscript or a `??` the way any other primary can.

    The self-host expression parser had no branch for it, so the statement
    holding one lowered as nothing."""
    source = (
        "type Cell = { value: Int }\n"
        "fn picked(c: Bool, a: Cell, b: Cell) -> Int {\n"
        "  return (if (c) { a } else { b }).value\n"
        "}\n"
        "fn ternary_picked(c: Bool, a: Cell, b: Cell) -> Int {\n"
        "  return (c ? a : b).value\n"
        "}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][0]["expr"]["target"]["kind"] == "if"
    # the block form and the ternary are the SAME node
    assert reference[0]["body"][0] == reference[1]["body"][0]
    assert native == reference


def test_native_ir_lowers_an_empty_template(lower_to_ir):
    """Item 391 — an empty template carries no segments at all. Splitting its
    segment list yielded one empty segment whose two-character tag was neither
    `t:` nor `v:`, so the parse failed where the reference reads an `interp` with
    an empty part list."""
    source = "fn blank() -> Str { return `` }\nfn filled(n: Int) -> Str { return `n=${n}` }\n"
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][0]["expr"] == {"kind": "interp", "parts": []}
    assert native == reference


def test_native_ir_types_a_match_used_as_a_value(lower_to_ir):
    """Item 391 — a `match` YIELDS a value, and the reference's checker types it
    by unifying the arm bodies.

    `infer` answered "" for one, so `t += match o { … }` lost the `operands` tag
    the lowering stamps on typed arithmetic — the one annotation in this
    projection a backend cannot re-derive. Each arm body is inferred under the
    arm's payload binding and joined with the same meet a ternary already uses,
    so a disagreement answers "" and stamps nothing."""
    source = (
        "fn accumulated(xs: List[Opt[Int]]) -> Int {\n"
        "  var t = 0\n"
        "  for (o of xs) { t += match o { Some(v) => v, None => 0 } }\n"
        "  return t\n"
        "}\n"
    )
    reference = compile_source(source)["functions"]
    native = json.loads(lower_to_ir(source))["functions"]
    assert reference[0]["body"][1]["body"][0]["value"]["operands"] == "Int"
    assert native == reference


# --------------------------------------------------------- item 391: the
# component dialect's host frontier and realm-placement prelude.
#
# Both shapes below were INVISIBLE to every oracle in this file before they were
# written, and that is the point of adding them. `cir_body` refuses a step it
# cannot lower, and a refused step drops the WHOLE `body` key rather than
# emitting a wrong one — so a component whose first statement is a host
# acquisition (or whose first line is an `isolate` pin) produced an IR entry with
# no `body` at all. The corpus oracle that walks bodies
# (`test_native_ir_matches_reference_bodies_where_covered`) iterates only the
# components that HAVE one, so a dropped body reads as "nothing to check" and the
# suite stayed green. These pin the presence as well as the content.

_HOST_SOURCE = """service Cache { fn put(key: Str, value: Str) -> Str }
component HonestCache provides cache: Cache {
  let store = effect Map.new() undo store.drop()
  provide cache {
    fn put(key, value) {
      effect store.insert(key, value)
      undo   store.remove(key)
      return key
    }
  }
}
"""


def test_native_ir_lowers_a_host_acquisition_in_a_component_body(lower_to_ir):
    """`let store = effect Map.new() undo store.drop()` — an upper-cased callable
    head is a HOST ACQUISITION (`{kind: "host", fn: "Map.new"}`), not a required
    service and not a scoped name. The native producer resolved neither, refused
    the step, and dropped the component body with it."""
    reference = compile_source(_HOST_SOURCE)["components"][0]
    native = json.loads(lower_to_ir(_HOST_SOURCE))["components"][0]
    assert "body" in native, "the component body is still dropped"
    assert reference["body"][0]["acquire"] == {"kind": "host", "fn": "Map.new",
                                               "args": []}
    assert native == reference


def test_a_host_locals_verb_is_a_call_and_not_a_stdlib_builtin(lower_to_ir):
    """The dual dispatch the acquisition buys: `remove` is spelled by BOTH the
    stdlib method table and the host Map surface, and on a host-acquired receiver
    it is the host verb — a plain `call` node selected by receiver KIND, never a
    `builtin`. Reading the builtin table first would produce a node the runtimes
    do not define for that receiver."""
    reference = compile_source(_HOST_SOURCE)["components"][0]
    undo = reference["body"][1]["methods"][0]["body"][0]["undo"]
    assert undo == {"kind": "call", "target": {"kind": "name", "id": "store"},
                    "method": "remove", "args": [{"kind": "name", "id": "key"}]}
    native = json.loads(lower_to_ir(_HOST_SOURCE))["components"][0]
    assert native["body"][1]["methods"][0]["body"][0]["undo"] == undo


def test_the_host_acquisition_oracle_is_not_vacuous(lower_to_ir):
    """NON-VACUITY for the two above: the comparison is a real one. A single
    byte changed in the expected acquisition — `Map.new` to `Map.nex` — must make
    it fail, and a component with no host acquisition must not gain a body key it
    did not have."""
    native = json.loads(lower_to_ir(_HOST_SOURCE))["components"][0]
    reference = compile_source(_HOST_SOURCE)["components"][0]
    corrupted = json.loads(json.dumps(reference))
    corrupted["body"][0]["acquire"]["fn"] = "Map.nex"
    # the `!=` is only evidence while the `==` holds: a producer that matched
    # nothing would pass the inequality on its own
    assert native == reference
    assert native != corrupted


def test_native_ir_keeps_host_provenance_for_an_effect_block_tail(lower_to_ir):
    """The block form of the same acquisition: `effect { …setup…; Map.new() }`
    binds a host local exactly as the bare form does, so its `undo` and every
    later read are host verbs. The block arm dropped the provenance, the `undo`
    did not lower, and the component went unlowered."""
    source = _HOST_SOURCE.replace(
        "let store = effect Map.new() undo store.drop()",
        "let store = effect {\n    let n = 1\n    Map.new()\n  } undo store.drop()")
    reference = compile_source(source)["components"][0]
    native = json.loads(lower_to_ir(source))["components"][0]
    assert "setup" in reference["body"][0]
    assert native == reference


# Issue #3350: a component `let-effect` binder goes through the reference's
# `_safe_name` (`Env.bind_local`), so a provider capture spelled like a host
# name (`ctx`) is declared as `ctx_` and every later read, in the `undo` and in
# the provide methods, is `ctx_`. The producer wrote the source spelling.
_CAPTURE_SOURCE = """service Store {{ fn get(key: Str) -> Opt[Int] }}
component Ledger provides store: Store {{
  let {name} = effect Map.new() undo {name}.drop()
  provide store {{
    fn get(key) = {name}.get(key)
  }}
}}
"""


@pytest.mark.parametrize("name,want", [("ctx", "ctx_"), ("self", "self_"),
                                       ("frame", "frame_"), ("store", "store")])
def test_native_ir_escapes_a_component_let_effect_binder_as_the_reference(
        lower_to_ir, name, want):
    source = _CAPTURE_SOURCE.format(name=name)
    reference = compile_source(source)["components"][0]
    native = json.loads(lower_to_ir(source))["components"][0]
    step = reference["body"][0]
    assert step["bind"] == want
    assert step["undo"]["target"] == {"kind": "name", "id": want}
    read = reference["body"][1]["methods"][0]["body"][0]["expr"]
    assert read["target"] == {"kind": "name", "id": want}
    assert "body" in native, "the component body is dropped"
    assert native == reference


_REALM_SOURCE = """service Store { fn put(key: Str, val: Str) }
service Reader { fn read(key: Str) -> Str }
component AuditReader requires store: Store provides reader: Reader {
  isolate reader in realm("r1")
  intercept store with { tags: ["audit", "v2"], level: 3, enabled: true, note: null }
  provide reader {
    fn read(key) { return "x" }
  }
}
"""


def test_native_ir_lowers_the_realm_placement_prelude(lower_to_ir):
    """`isolate <key> in realm("…")` and `intercept <key> with { … }` are
    component HEADER declarations that emit no activation step. The body walk had
    no arm for either, so it refused at the first one and the component lost its
    `body`, its `isolate` and its `intercept` together."""
    reference = compile_source(_REALM_SOURCE)["components"][0]
    native = json.loads(lower_to_ir(_REALM_SOURCE))["components"][0]
    assert reference["isolate"] == {"reader": "r1"}
    assert reference["intercept"] == {
        "store": {"tags": ["audit", "v2"], "level": 3, "enabled": True,
                  "note": None}}
    assert native == reference


def test_the_prelude_tables_keep_the_references_key_order(lower_to_ir):
    """`isolate` and `intercept` are stamped AFTER `body`, which is the order the
    reference writes them in. It is not cosmetic: `crates/revl-gate` reads the
    interchange document through `serde_json` with `preserve_order`, so a record's
    fields reach the native emitter in DOCUMENT order, and a table written before
    `body` would reach it in a different one than the reference's."""
    reference = compile_source(_REALM_SOURCE)["components"][0]
    native = json.loads(lower_to_ir(_REALM_SOURCE))["components"][0]
    assert list(reference) == ["name", "source", "config", "requires",
                              "provides", "body", "isolate", "intercept"]
    assert list(native) == list(reference)


def test_the_prelude_oracle_is_not_vacuous(lower_to_ir):
    """NON-VACUITY: one byte changed in the expected realm label fails the
    comparison, and a metadata value the record-literal grammar does not admit
    withholds the whole table rather than stamping a guess."""
    native = json.loads(lower_to_ir(_REALM_SOURCE))["components"][0]
    reference = compile_source(_REALM_SOURCE)["components"][0]
    corrupted = json.loads(json.dumps(reference))
    corrupted["isolate"]["reader"] = "r2"
    assert native == reference
    assert native != corrupted
    # and the metadata grammar itself is the reference's: a value outside
    # `Parser.record_literal` (a name rather than a literal) is refused at PARSE
    # time there, so the producer never has to guess at one
    with pytest.raises(Exception):
        compile_source(_REALM_SOURCE.replace("level: 3", "level: tag"))


IDEMPOTENT_FIXTURE = ROOT / "tests" / "fixtures" / "extern_idempotent_deferred.rvl"


@pytest.mark.parametrize("mods", [
    "idempotent", "idempotent(key: id)", "deferred", "deferred idempotent",
    "deferred idempotent(key: id)", "idempotent(key: id) deferred",
])
def test_idempotent_and_deferred_externs_lower_to_the_reference(lower_to_ir,
                                                                mods):
    """Item 309's `idempotent` modifier, its `idempotent(key: p)` role and item
    245's `deferred` sit in the extern modifier slot, in either order. The
    reference writes `deferred`, `idempotent`, `idempotency_key` and the
    `register` (`keyed` for a keyed claim, `declared` for a bare one). The
    self-host producer read only `async` there, so every one of these left the
    covered surface and the whole `externs` section was dropped."""
    source = (
        f"extern emission {mods} fn deliver(id: Str, body: Str) = @py {{ return }}\n"
        "service Ops { fn ping() -> Int }\n"
        "component Mailer provides ops: Ops {\n"
        '  emit deliver("k1", "hi")\n'
        "  provide ops { fn ping() = 1 }\n"
        "}\n")
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert "externs" in native, "the externs section was dropped"
    assert native["externs"] == reference["externs"]


def test_the_idempotent_fixture_lowers_to_the_reference(lower_to_ir):
    source = IDEMPOTENT_FIXTURE.read_text(encoding="utf-8")
    reference = compile_files([str(IDEMPOTENT_FIXTURE)])
    native = json.loads(lower_to_ir(source))
    assert [e.get("register") for e in reference["externs"]] == ["declared",
                                                                 "keyed"]
    assert native["externs"] == reference["externs"]


def test_declared_extern_reach_lowers_to_the_reference(lower_to_ir):
    """Issue #2971: `reaches [...]` after the extern return type lowers to the
    reference's `reach: {"caps", "basis"}` key in the self-host producer. The
    clause sits outside the item-241 covered surface until the producer reads
    it, so before this the declaration either dropped the whole `externs`
    section or emitted an entry without the key."""
    source = (
        "extern emission[fs] fn write(p: Str) -> Int\n"
        "reaches [fs]\n"
        "= @py { return 1 }\n"
        "extern pure fn env(n: Str) -> Str\n"
        "reaches [*]\n"
        "= @py { return n }\n"
        "extern pure fn none(n: Int) -> Int\n"
        "reaches []\n"
        "= @py { return n }\n"
        "extern pure fn plain(n: Int) -> Int\n"
        "= @py { return n }\n")
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    assert "externs" in native, "the externs section was dropped"
    assert native["externs"] == reference["externs"]
    reaches = {e["name"]: e.get("reach") for e in native["externs"]}
    assert reaches["write"] == {"caps": ["fs"], "basis": "declared"}
    assert reaches["env"] == {"caps": ["*"], "basis": "declared"}
    assert reaches["none"] == {"caps": [], "basis": "declared"}
    assert reaches["plain"] is None


# ------------------------------------------- issue #2012: bound secrets
#
# `secret NAME for CAP` is a top-level statement that binds a NAME to a
# CAPABILITY, and the reference's `_lower_secrets` (src/revl/lower.py) writes it
# into the IR twice: a top-level `secrets` row per declaration (`name` +
# `capability`, in declaration order) and a `secrets` NAME LIST stamped on every
# `emission` extern whose capability scope serves the bound capability. The
# native producer read neither — `secret` heads a statement, and no walker in
# `selfhost/lower.rvl` named it — so the whole seam was absent from the native
# IR while the GATE refused the document outright (`BAD|unexpected token at top
# level`).
#
# The one document in the tree that binds a secret sits OUTSIDE every census
# corpus directory (`tests/noncensus_corpus/`, deliberately, so a native
# false-reject never had to enter the census baseline), which is exactly why no
# oracle in this file globbed it. So this test names it rather than relying on
# the corpus: a round trip that no glob can silently stop covering.
BOUND_SECRET_DOC = (ROOT / "tests" / "noncensus_corpus"
                    / "emit_ts_bound_secret.rvl")


def test_native_ir_lowers_a_capability_bound_secret(lower_to_ir):
    """Both halves of the IR, asserted against the reference on the one document
    that binds a secret. `ping` is the control: it is an `emission`-free extern
    on the SAME tier as the two bound ones, so the reference stamps it with no
    `secrets` key at all — the seam belongs to the externs that SERVE the
    capability, not to every extern in the document."""
    source = BOUND_SECRET_DOC.read_text(encoding="utf-8")
    reference = compile_files([str(BOUND_SECRET_DOC)])
    native = json.loads(lower_to_ir(source))

    # the reference's own answer, stated so the comparison cannot pass vacuously
    assert reference["secrets"] == [
        {"name": "api_key", "capability": "net.send"},
        {"name": "audit_key", "capability": "net.send"},
    ]

    assert "secrets" in native, "the `secrets` section was dropped"
    assert native["secrets"] == reference["secrets"]

    assert "externs" in native, "the `externs` section was dropped"
    assert [(e["name"], e.get("secrets")) for e in native["externs"]] == [
        ("send", ["api_key", "audit_key"]),
        ("send_async", ["api_key", "audit_key"]),
        ("ping", None),
    ]
    assert native["externs"] == reference["externs"]


# The four shapes `_lower_secrets` refuses, each on the smallest program that
# reaches it, and the line the reference stamps the refusal with. `admit_src` is
# the gate's wire (`<TAG>|<msg>`) and `secret_scan` the sink row; the reference
# raises a `RevlError` with NO `code`, so the tag `SECRET` is the gate's own
# name for it and the MESSAGE is the part that must be byte-identical.
_SECRET_REFUSALS = [
    ("nowhere", "no emission extern serves the capability", 1,
     "secret api_key for net.send\n"
     "extern emission fn send(m: Str) -> Int = @ts { return 1 }\n"),
    ("duplicate", "the same NAME is declared twice", 2,
     "secret api_key for send\n"
     "secret api_key for send\n"
     "extern emission fn send(m: Str) -> Int = @ts { return 1 }\n"),
    ("collision", "the NAME is also a parameter of a bound extern", 1,
     "secret api_key for send\n"
     "extern emission fn send(api_key: Str) -> Int = @ts { return 1 }\n"),
    ("tier", "the only bound body is on a tier with no injection", 1,
     "secret api_key for send\n"
     "extern emission fn send(m: Str) -> Int = @wasm { return 1 }\n"),
]


_SECRET_MESSAGES = {
    "nowhere":
        "secret `api_key` is bound to capability `net.send`, but no emission "
        "extern serves it - the key would be injected nowhere",
    "duplicate": "duplicate secret `api_key`",
    "collision":
        "secret `api_key` collides with a parameter of extern `send` - the "
        "injected secret local would shadow the parameter",
    "tier":
        "secret `api_key` is bound to a capability whose only extern body is on "
        "the @wasm tier, which has no plug-time secret injection (emission "
        "extern `send`)",
}


@pytest.mark.parametrize("name,why,line,src", _SECRET_REFUSALS,
                         ids=[c[0] for c in _SECRET_REFUSALS])
def test_the_native_gate_refuses_a_bad_secret_binding(ns, name, why, line, src):
    """`_lower_secrets` runs at the END of lowering, after `_lower_externs`, so
    each of these is the program's FIRST refusal and both frontends report it
    alone. The message is the reference's, byte for byte (see the message table
    above), and the LINE is the `secret` declaration's — which is also what pins
    `admit_all`'s row, since the census engine reads a refusal's line off that
    sink and falls back to 0 (i.e. "no line") when the row is missing."""
    try:
        compile_source(src, "secret.rvl")
        raise AssertionError(f"{name}: the reference admitted this program")
    except RevlError as exc:
        assert exc.code is None, (name, exc.code)
        assert exc.line == line, (name, exc.line, line)
        assert exc.message == _SECRET_MESSAGES[name], (name, exc.message)

    wire = ns["admit_src"](src)
    assert wire == f"SECRET|{_SECRET_MESSAGES[name]}", (name, why, wire)
    assert ns["admit_all"](src) == f"{line}|{wire}", (name, ns["admit_all"](src))


# Item 130 §4.5/§6c: a stream's `replay(…)`. The provider declares the backlog,
# on its own `effect Stream.source() replay(…)` or on a `requires <k>:
# Stream[T] replay(…)`, and a `subscribe … replay(…)` asks for part of it. The
# request rides the subscription's acquire node and step; a required stream's
# declaration is the component's `stream_replay` table, after `body`.
_REPLAY_EVENT = ("event E(key: id) { id: Str, n: Int }\n"
                 "service Sink { emission fn write(v: Str) }\n")
_REPLAY_ITER = "  every o in sub { emit sink.write(o.id) }\n"


def _replay_local(decl: str, request: str, marker: str = "") -> str:
    return ("component C {\n"
            f"  let src = {marker}effect Stream.source() {decl} undo src.close()\n"
            f"  let sub = subscribe src {request} undo sub.close()\n"
            "}\n")


def _replay_required(header: str, body: str) -> str:
    return (_REPLAY_EVENT + f"component H requires {header} {{\n" + body + "}\n")


_REPLAY_ADMITTED = {
    "subscribe": _replay_local("replay(4)", "replay(2)"),
    "subscribe-whole-backlog": _replay_local("replay(4)", "replay(4)"),
    "subscribe-among-qualifiers": _replay_local(
        "replay(4)", "policy block replay(2) buffer 8 drain 5s"),
    "subscribe-before-policy": _replay_local("replay(4)", "replay(2) policy drop_oldest"),
    "subscribe-staged": "component C {\n"
        "  let src = effect Stream.source() replay(4) undo src.close()\n"
        "  let sub = subscribe src.take(3) replay(2) undo sub.close()\n}\n",
    "subscribe-cursor": _replay_local('replay(from: "orders")', 'replay(from: "orders")'),
    "subscribe-cursor-qualified": _replay_local(
        'replay(from: "orders")', 'replay(from: "orders") policy block buffer 4 drain 2s'),
    "verified-source": _replay_local("replay(4)", "replay(2)", marker="verified "),
    "block-source": "component C {\n"
        "  let src = effect { Stream.source() } replay(4) undo src.close()\n"
        "  let sub = subscribe src replay(2) undo sub.close()\n}\n",
    "block-source-with-setup": "component C {\n"
        "  let src = verified effect {\n    let n = 1\n    Stream.source()\n"
        '  } replay(from: "o") undo src.close()\n'
        '  let sub = subscribe src replay(from: "o") undo sub.close()\n}\n',
    "required-handler": _replay_required(
        "sink: Sink, feed: Stream[E] replay(4)",
        "  on E as e {\n    emit sink.write(e.id)\n  }\n"),
    "required-subscribe": _replay_required(
        "sink: Sink, feed: Stream[E] replay(4)",
        "  let sub = subscribe feed replay(2) undo sub.close()\n" + _REPLAY_ITER),
    "required-cursor": _replay_required(
        'sink: Sink, feed: Stream[E] replay(from: "orders")',
        '  let sub = subscribe feed replay(from: "orders") undo sub.close()\n'
        + _REPLAY_ITER),
    "required-unsubscribed": _replay_required(
        "sink: Sink, feed: Stream[E] replay(4)",
        '  every 1s { emit sink.write("x") }\n'),
    "required-two-clauses": _replay_required(
        'b: Stream[E] replay(from: "q") requires sink: Sink, a: Stream[E] replay(5)',
        '  every 1s { emit sink.write("x") }\n'),
}


def _key_lists(node, path="$"):
    """Every dict's key list in `node`, by path, so key ORDER is compared too."""
    out = []
    if isinstance(node, dict):
        out.append((path, list(node)))
        for k, v in node.items():
            out.extend(_key_lists(v, f"{path}.{k}"))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out.extend(_key_lists(v, f"{path}[{i}]"))
    return out


@pytest.mark.parametrize("name", list(_REPLAY_ADMITTED))
def test_native_ir_lowers_replay_qualifiers(lower_to_ir, name):
    source = _REPLAY_ADMITTED[name]
    reference = compile_source(source)
    native = json.loads(lower_to_ir(source))
    # the reference's own answer, so the comparison cannot pass vacuously
    assert "replay" in json.dumps(reference["components"])
    assert "unlowered" not in native["components"][0], native["components"][0]
    assert _key_lists(native["components"]) == _key_lists(reference["components"])
    assert native["components"] == reference["components"]
    assert native["ir_version"] == reference["ir_version"]


# Each program the reference refuses over a `replay(…)`: an undeclared request,
# one asking more than the backlog or another shape than declared, a fan-in, a
# cursor over a derived stream or a lossy policy, a malformed argument, and a
# declaration on something that holds no backlog. The native pipeline refuses
# each one too: the checker refuses it, or the component stays unlowered.
_REPLAY_REFUSED = {
    "undeclared": _replay_local("", "replay(2)"),
    "more-than-declared": _replay_local("replay(4)", "replay(5)"),
    "cursor-on-count": _replay_local("replay(4)", 'replay(from: "orders")'),
    "count-on-cursor": _replay_local('replay(from: "orders")', "replay(2)"),
    "other-cursor": _replay_local('replay(from: "orders")', 'replay(from: "other")'),
    "computed-cursor": _replay_local('replay(from: "orders")',
                                     'replay(from: "or" + "ders")'),
    "cursor-staged": "component C {\n"
        '  let src = effect Stream.source() replay(from: "o") undo src.close()\n'
        '  let sub = subscribe src.take(2) replay(from: "o") undo sub.close()\n}\n',
    "cursor-lossy": _replay_local('replay(from: "o")', 'replay(from: "o") policy drop_newest'),
    "zero": _replay_local("replay(4)", "replay(0)"),
    "empty": _replay_local("replay(4)", "replay()"),
    "twice": _replay_local("replay(4)", "replay(2) replay(2)"),
    "merge": "component C {\n"
        "  let a = effect Stream.source() replay(4) undo a.close()\n"
        "  let b = effect Stream.source() replay(4) undo b.close()\n"
        "  let sub = subscribe merge(a, b) replay(2) undo sub.close()\n}\n",
    "block-more-than-declared": "component C {\n"
        "  let src = effect {\n    let n = 1\n    Stream.source()\n"
        "  } replay(4) undo src.close()\n"
        "  let sub = subscribe src replay(5) undo sub.close()\n}\n",
    "required-more-than-declared": _replay_required(
        "sink: Sink, feed: Stream[E] replay(2)",
        "  let sub = subscribe feed replay(3) undo sub.close()\n" + _REPLAY_ITER),
    "required-undeclared": _replay_required(
        "sink: Sink, feed: Stream[E]",
        "  let sub = subscribe feed replay(3) undo sub.close()\n" + _REPLAY_ITER),
    "required-zero": _replay_required(
        "sink: Sink, feed: Stream[E] replay(0)", '  every 1s { emit sink.write("x") }\n'),
    "required-computed-cursor": _replay_required(
        'sink: Sink, feed: Stream[E] replay(from: "a" + "b")',
        '  every 1s { emit sink.write("x") }\n'),
    "required-empty-cursor": _replay_required(
        'sink: Sink, feed: Stream[E] replay(from: "")', '  every 1s { emit sink.write("x") }\n'),
    "required-service": _replay_required(
        "sink: Sink replay(4), feed: Stream[E]", '  every 1s { emit sink.write("x") }\n'),
}


@pytest.mark.parametrize("name", list(_REPLAY_REFUSED))
def test_the_native_pipeline_refuses_what_the_reference_refuses_for_replay(
        ns, name):
    source = _REPLAY_REFUSED[name]
    with pytest.raises(RevlError):
        compile_source(source)
    unlowered = [c["unlowered"] for c in json.loads(ns["lower_to_ir"](source))["components"]
                 if "unlowered" in c]
    assert ns["admit_src"](source) != "" or unlowered, name


# What an `emit` head may name: an operation or a callable the reference's
# `_is_emission_call` holds to be an emission, and nothing else. The gate refuses
# with the reference's own message.
_STEP_SERVICES = ("event E(key: id) { id: Str, n: Int }\n"
                  "service Sink { emission async fn write(v: Str) "
                  "emission fn put(v: Str) fn ok(v: Str) -> Str }\n")
_STEP_SUB = ("  let src = effect Stream.source() undo src.close()\n"
             "  let sub = subscribe src undo sub.close()\n")


def _steps_local(body: str) -> str:
    return (_STEP_SERVICES + "component C requires sink: Sink {\n"
            + _STEP_SUB + body + "}\n")


# Externs and a spawned provider: what an `emit` head reaches besides a
# required service (`_is_emission_call`).
_STEP_REACH = ("extern pure fn pf(x: Str) -> Str = @py { return x }\n"
               "extern emission fn ef(x: Str) -> Str = @py { return x }\n"
               "extern emission fn eu(x: Str) = @py { return }\n"
               "service Inner { emission fn charge(m: Str) fn peek(m: Str) -> Str }\n"
               "component Worker provides inner: Inner {\n"
               "  provide inner { fn charge(m) { return } fn peek(m) { return m } }\n}\n")


def _steps_reach(body: str, sub: bool = True) -> str:
    return (_STEP_SERVICES + _STEP_REACH + "component C requires sink: Sink {\n"
            + "  let w = effect spawn Worker with { } undo w.dispose()\n"
            + (_STEP_SUB if sub else "") + body + "}\n")


def _top_reach(body: str) -> str:
    return (_STEP_SERVICES + _STEP_REACH + "component C requires sink: Sink {\n"
            + body + "}\n")


def _top_handler(body: str) -> str:
    return (_STEP_SERVICES + _STEP_REACH
            + "component H requires sink: Sink, feed: Stream[E] {\n"
            + body + "}\n")


def _method(body: str, param: str = "", emission: str = "emission ") -> str:
    name = param.partition(":")[0]
    return (_STEP_SERVICES + _STEP_REACH
            + "service Svc { " + emission + "fn go(x: Str" + param + ") -> Int }\n"
            + "component C requires sink: Sink provides svc: Svc {\n"
            + "  let w = effect spawn Worker with { } undo w.dispose()\n"
            + "  provide svc {\n    fn go(x" + name + ") {\n " + body
            + "\n return 1 }\n  }\n}\n")


# The positive half of the `emit` head rule: a crossing through a spawn handle
# or an emission extern is admitted and lowers as the reference's, in a timer,
# an iteration and a component body.
_EMISSION_HEADS = {
    "timer-handle-emission": _steps_reach('  every 1s { emit w.inner.charge("t") }\n'),
    "every-in-emission-extern": _steps_reach("  every o in sub { emit eu(o) }\n"),
    "component-emission-extern": _steps_reach('  emit eu("t")\n', sub=False),
    "bound-in-a-sum": _method('let r = emit ef(x) + "a"'),
    "bound-beside-another": _method("let r = emit ef(x) + emit ef(x)"),
    "bound-in-a-comparison": _method('var r = emit ef(x) == x && x == "a"'),
    "bound-in-a-condition": _method('let r = emit ef(x) == "a" ? x : pf(x)'),
}


@pytest.mark.parametrize("name", list(_EMISSION_HEADS))
def test_an_emission_head_is_admitted_and_lowers_as_the_reference(ns, name):
    source = _EMISSION_HEADS[name]
    reference = compile_source(source)
    assert ns["admit_src"](source) == ""
    native = json.loads(ns["lower_to_ir"](source))
    assert all("unlowered" not in c for c in native["components"]), native
    assert native["components"] == reference["components"]


def _refused_as_the_reference(ns, source: str, message: str) -> None:
    with pytest.raises(RevlError) as refused:
        compile_source(source)
    assert message in str(refused.value)
    assert ns["admit_src"](source) == "G4|" + message


def _not_emission(head: str) -> str:
    return f"`emit` on {head}, which is not declared `emission`"


# Fns whose emission sits in a statement `p_stmts` keeps no expression of, or
# that only name the extern: the reference follows a mention by name
# (`emission_analysis._calls_in`), so `emit g(...)` is admitted.
_REACHES_AN_EMISSION = {
    "compound-assignment": "fn g(x: Str) -> Str { var y = x\n  y += ef(x)\n  return y }\n",
    "assert": 'fn g(x: Str) -> Str { assert ef(x) == "a"\n  return x }\n',
    "assert-in-an-if": 'fn g(x: Str) -> Str { if (x == "a") { assert ef(x) == "a" }\n'
                       "  return x }\n",
    "record-pattern": "fn g(x: Str) -> Str { let { a } = { a: ef(x) }\n  return a }\n",
    "assert-in-a-block-arm": (
        'fn g(x: Str) -> Str { return match Some(x) { Some(q) => { assert ef(q) == "a"\n'
        "  q }, None => x } }\n"),
    "named-in-a-compound-assignment": (
        "fn g(ef: Str) -> Str { var y = ef\n  y += ef\n  return y }\n"),
    "through-another-fn": ('fn k(x: Str) -> Str { assert ef(x) == "a"\n  return x }\n'
                           "fn g(x: Str) -> Str { return k(x) }\n"),
    "parameter-of-the-same-name": "fn g(ef: Str) -> Str { return ef }\n",
    "local-of-the-same-name": "fn g(x: Str) -> Str { let ef = x\n  return ef }\n",
    "decode-in-an-assert": (
        "type DecodeError = { path: Str, expected: Str, found: Str }\n"
        "type Note = { a: Str }\nfn g(ef: Str) -> Str {\n"
        "  assert match decode Note from ef { Ok(_) => true, Err(_) => false }\n"
        '  return "a" }\n'),
    "encode-in-an-assert": 'fn g(ef: Str) -> Str { assert encode ef == "a"\n  return "a" }\n',
}


# name -> (source, the head as the reference names it)
_NON_EMISSION_HEADS = {
    "timer-service": (_steps_local('  every 1s { emit sink.ok("t") }\n'), "`sink.ok`"),
    "timer-handle": (_steps_reach('  every 1s { emit w.inner.peek("t") }\n'), "`inner.peek`"),
    "timer-extern": (_steps_reach('  every 1s { emit pf("t") }\n'), "a fn expression"),
    "every-in-handle": (_steps_reach("  every o in sub { emit w.inner.peek(o) }\n"),
                        "`inner.peek`"),
    "every-in-extern": (_steps_reach("  every o in sub { emit pf(o) }\n"), "a fn expression"),
    "on-required-extern": (_top_handler("  on E as e { emit pf(e.id) }\n"), "a fn expression"),
    "component-service": (_top_reach('  emit sink.ok("t")\n'), "`sink.ok`"),
    "component-handle": (_steps_reach('  emit w.inner.peek("t")\n', sub=False), "`inner.peek`"),
    "component-extern": (_top_reach('  emit pf("t")\n'), "a fn expression"),
    "component-builtin": (_top_reach('  emit "a".trim()\n'), "a builtin expression"),
    "component-host": (_top_reach('  emit Job.run("a")\n'), "a host expression"),
    "component-constructor": (_top_reach('  emit Some("a")\n'), "a call to `None`"),
    "component-compensate": (_top_reach('  emit eu("a") compensate emit pf("b")\n'),
                             "a fn expression"),
    "nested-marker": (_top_reach('  emit (emit pf("a"))\n'), "a fn expression"),
    "method-parameter": (_method("emit x"), "a name expression"),
    "method-parameter-builtin": (_method("emit x.trim()"), "a builtin expression"),
    "method-in-an-if": (_method('if (x == "a") { emit pf(x) }'), "a fn expression"),
    "method-bound": (_method("let r = emit pf(x)"), "a fn expression"),
    "method-bound-in-a-sum": (_method('let r = emit pf(x) + "a"'), "a fn expression"),
    "method-bound-sum": (_method('let r = emit (ef(x) + "a")'), "a bin expression"),
    "method-in-a-list": (_method("let r = [emit pf(x)]"), "a fn expression"),
    "method-handle-alias": (_method("let t = w.inner\n emit t.peek(x)"), "`inner.peek`"),
    "method-local-arrow": (_method("let f = (y: Str) => pf(y)\n emit f(x)"),
                           "a call to `None`"),
    "method-parameter-named-as-a-fn": (
        _REACHES_AN_EMISSION["assert"] + _method("emit g(x)", ", g: (Str) -> Str"),
        "a call to `None`"),
    "method-delegate": (_method("emit d.ok(x)", ", d: Delegate[Sink]"), "a call to `ok`"),
    "method-service-parameter": (_method("emit d.ok(x)", ", d: Sink"), "a call to `ok`"),
}


@pytest.mark.parametrize("name", list(_NON_EMISSION_HEADS))
def test_an_emit_head_that_is_no_emission_is_refused_as_the_reference(ns, name):
    source, head = _NON_EMISSION_HEADS[name]
    _refused_as_the_reference(ns, source, _not_emission(head))


# The gate names a head that is no call by its node kind, as `_node_desc` does.
_HEAD_KINDS = {
    "lit": '"a"', "bin": "1 + 2", "un": "!true", "format": '`a ${pf("b")}`',
    "list": "[1]", "index": "[1][0]", "if": '(1 > 0 ? "a" : "b")',
    "encode": 'encode "a"', "config": "config.why", "record": '{ a: "x" }',
}


@pytest.mark.parametrize("kind", list(_HEAD_KINDS))
def test_an_emit_head_that_is_no_call_is_named_by_its_kind(ns, kind):
    source = _top_reach('  config { why: Str = "w" }\n  emit ' + _HEAD_KINDS[kind] + "\n")
    _refused_as_the_reference(ns, source, _not_emission(f"a {kind} expression"))


# A type refusal inside the head's own statement comes first, as it does where
# the reference lowers the head before it judges it.
def test_a_type_refusal_in_an_emit_head_comes_before_the_head(ns):
    for source in (_top_reach("  emit pf(1)\n"), _method("emit pf(1)")):
        with pytest.raises(RevlError, match="argument 1 of `pf"):
            compile_source(source)
        assert ns["admit_src"](source) == "T1|argument 1 of `pf(...)` expects `Str`, got `Int`"


# A fn whose body names no emission.
_KNOWN_PURE = {
    "a-pure-call": 'fn g(x: Str) -> Str { assert pf(x) == "a"\n  return x }\n',
    "an-unread-parameter": 'fn g(ef: Str) -> Str { return "a" }\n',
    "an-unread-local": 'fn g(x: Str) -> Str { let ef = x\n  return "a" }\n',
    "a-field-name": "fn g(x: Str) -> Str { let r = { ef: x }\n  return r.ef }\n",
    "template-text": "fn g(x: Str) -> Str { return `ef ${x}` }\n",
}


@pytest.mark.parametrize("name", list(_REACHES_AN_EMISSION))
def test_an_emit_of_a_fn_that_reaches_an_emission_in_any_statement_lowers(ns, name):
    source = _REACHES_AN_EMISSION[name] + _top_reach('  emit g("a")\n')
    reference = compile_source(source)
    assert ns["admit_src"](source) == ""
    native = json.loads(ns["lower_to_ir"](source))
    assert all("unlowered" not in c for c in native["components"]), native
    assert native["components"] == reference["components"]


@pytest.mark.parametrize("name", list(_KNOWN_PURE))
def test_an_emit_of_a_fn_that_reaches_no_emission_is_refused(ns, name):
    source = _KNOWN_PURE[name] + _top_reach('  emit g("a")\n')
    _refused_as_the_reference(ns, source, _not_emission("a fn expression"))


# The same fns against the provider's bound: a method not declared `emission` may
# not reach the extern through `g`.
@pytest.mark.parametrize("name", ["compound-assignment", "assert", "record-pattern",
                                  "through-another-fn"])
def test_a_plain_method_may_not_reach_an_emission_through_any_statement(ns, name):
    decl = _REACHES_AN_EMISSION[name]
    _refused_as_the_reference(
        ns, decl + _method("emit g(x)", emission=""),
        "`Svc.go` is declared plain, but this implementation reaches `a host emission`, `g()`")


# The bound covers a delegated operation too.
def test_a_plain_method_may_not_reach_a_delegated_emission(ns):
    _refused_as_the_reference(
        ns, _method("emit d.put(x)", ", d: Delegate[Sink]", ""),
        "`Svc.go` is declared plain, but this implementation reaches `Delegate.put`")


# The bound reads the body and not the marker. A parameter named as the fn is a
# local, so a call of it reaches nothing.
def test_the_bound_of_a_plain_method_names_a_call_and_not_a_parameter(ns):
    decl = _REACHES_AN_EMISSION["assert"]
    source = decl + _method("let r = g(x)", emission="")
    with pytest.raises(RevlError):
        compile_source(source)
    assert ns["admit_src"](source) == (
        "G4|`Svc.go` is declared plain, but this implementation reaches `g()`")
    source = decl + _method("let r = g(x)", ", g: (Str) -> Str", "")
    compile_source(source)
    assert ns["admit_src"](source) == ""


# An approval an extern requires is owed by an `emit` of a fn that reaches it in
# any statement.
def test_an_emit_of_a_fn_owes_the_approval_its_whole_body_reaches(ns):
    decl = ("extern emission fn wipe(x: Str) -> Str requires approval = @py { return x }\n"
            'fn g(x: Str) -> Str { assert wipe(x) == "a"\n  return x }\n')
    source = decl + _top_reach('  emit g("a")\n')
    with pytest.raises(RevlError, match="approval") as refused:
        compile_source(source)
    assert ns["admit_src"](source).split("|", 1)[1] in str(refused.value)


# A provide method's `Delegate[S]` parameter reaches S's operations
# (`_is_emission_call` and `_service_receiver_decl` unwrap it), so an `emit`
# through it is admitted. A handler has no `Delegate[S]` binder to emit through.
_DELEGATE_HEADS = {
    "method-emit-delegated-emission": _method("emit d.put(x)", ", d: Delegate[Sink]"),
    "method-emit-delegated-emission-plain-arg": _method(
        "emit d.put(d.ok(x))", ", d: Delegate[Sink]"),
}


@pytest.mark.parametrize("name", list(_DELEGATE_HEADS))
def test_the_gate_admits_an_emit_through_a_delegated_service(ns, name):
    source = _DELEGATE_HEADS[name]
    compile_source(source)
    assert ns["admit_src"](source) == ""


# The type of these receivers is not inferred, so the gate cannot tell whether
# the operation is the service's. The reference admits each.
def _receiver_method(decls: str, param: str, body: str) -> str:
    return (_STEP_SERVICES + _STEP_REACH + decls
            + "service Svc { emission fn go(s: " + param + ", x: Str) -> Int }\n"
            + "component C requires sink: Sink provides svc: Svc {\n"
            + "  let w = effect spawn Worker with { } undo w.dispose()\n"
            + "  provide svc {\n    fn go(s, x) { " + body + " return 1 }\n  }\n}\n")


_UNTYPED_RECEIVERS = {
    "fn-result": _receiver_method(
        "fn idf(a: Sink) -> Sink { return a }\n", "Sink", "emit idf(s).put(x)"),
    "generic-fn-result": _receiver_method(
        "fn idf[T](a: T) -> T { return a }\n", "Sink", "emit idf(s).put(x)"),
    "generic-fn-over-a-list": _receiver_method(
        "fn hd[T](a: List[T]) -> T { return a[0] }\n", "List[Sink]", "emit hd(s).put(x)"),
    "generic-fn-over-a-delegate": _receiver_method(
        "fn idf[T](a: T) -> T { return a }\n", "Delegate[Sink]", "emit idf(s).put(x)"),
    "generic-fn-over-a-handle-field": _receiver_method(
        "fn idf[T](a: T) -> T { return a }\n", "Sink", "emit idf(w.inner).charge(x)"),
}


@pytest.mark.parametrize("name", list(_UNTYPED_RECEIVERS))
def test_the_gate_admits_an_emit_on_a_receiver_it_cannot_type(ns, name):
    source = _UNTYPED_RECEIVERS[name]
    compile_source(source)
    assert ns["admit_src"](source) == ""


def test_a_nested_emit_marker_is_admitted_as_the_reference(ns):
    source = _top_reach('  emit (emit sink.put("a"))\n')
    compile_source(source)
    assert ns["admit_src"](source) == ""


# What an imported name reaches is not in the document, so a fn that calls one
# is not known to emit nothing. The reference reads the module and admits each.
_USED_MODULE = {"sh.rvl": (
    "pub extern emission fn sh(x: Str) -> Str = @py { return x }\n"
    "pub fn relay(x: Str) -> Str { return sh(x) }\n")}


def _user(use: str, fns: str, step: str = 'emit rl("a")') -> str:
    return (f'use "sh.rvl" {use}\n{fns}'
            "service Svc { emission fn go(x: Str) -> Int }\n"
            "component C provides svc: Svc {\n"
            "  provide svc { fn go(x) { " + step + "\n return 1 } }\n}\n")


_USED_NAMES = {
    "an-emission-extern": _user("{ sh }", "fn rl(x: Str) -> Str { return sh(x) }\n"),
    "a-fn": _user("{ relay }", "fn rl(x: Str) -> Str { return relay(x) }\n"),
    "a-renamed-extern": _user("{ sh as run }", "fn rl(x: Str) -> Str { return run(x) }\n"),
    "a-module-alias": _user("as m", "fn rl(x: Str) -> Str { return m.relay(x) }\n"),
    "through-another-fn": _user("{ sh }", "fn rl(x: Str) -> Str { return in1(x) }\n"
                                          "fn in1(x: Str) -> Str { return sh(x) }\n"),
    "in-an-assert": _user("{ sh }", "fn rl(x: Str) -> Str { assert sh(x) == x\n return x }\n"),
}


@pytest.mark.parametrize("name", list(_USED_NAMES))
def test_the_gate_admits_an_emit_of_a_fn_that_reaches_an_imported_name(ns, name):
    source = _USED_NAMES[name]
    compile_source(source, modules=_USED_MODULE)
    assert ns["admit_src"](source) == ""


def test_an_emit_of_a_pure_fn_beside_an_import_is_refused(ns):
    source = _user("{ sh }", "fn rl(x: Str) -> Str { return x }\n")
    message = _not_emission("a fn expression")
    with pytest.raises(RevlError) as refused:
        compile_source(source, modules=_USED_MODULE)
    assert message in str(refused.value)
    assert ns["admit_src"](source) == "G4|" + message

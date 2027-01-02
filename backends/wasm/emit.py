"""revl backend-IR -> WAT emitter for the cordis-wasm substrate tier.

Target: the cordis-wasm runtime (~/Projects/cordis-wasm), where the paradigm
is enforced by the sandbox: a component's coeffect specification IS its Wasm
import section, its provision IS its `provide:<key>.<op>` exports, and
confinement is the instruction set (its DESIGN.md maps the calculus to the
substrate 1:1).

Lowering — the paper's §6.7 state machine, literally:

- each body step is one iteration of the exported `activate_step() -> i32`
  (1 = more, 0 = done); a mutable global `$__step` records progress;
- every `effect`/`emit-with-compensate` step's undo expression compiles into
  the exported `deactivate()`, guarded by `$__step >= <n>` and ordered
  newest-first — so partial rollback after a divert or trap reverts exactly
  the completed steps' inverses (paper §4.3.2), with no host bookkeeping;
- `provide` steps contribute `provide:<key>.<op>` exports; the runtime
  stages them at instantiation and publishes at L-Finish (its own R5);
- `req` calls compile to `coeffect:<key>` imports — the committed view is
  the linker binding itself, alive through this component's whole teardown.

Widths: `Int` is **i64** — 64-bit two's complement with trapping overflow, as
docs/arithmetic.md specifies for every tier, and `Float` is the native **f64**.
Linear-memory *addresses* stay i32 (wasm32 addressing is 32-bit), as do Bool,
Int32 and the internal counters, so this emitter deliberately uses several
widths and `_wasm_ty` is the single place that decides which.

Tier restrictions (cordis-wasm status: core Wasm, sync base calculus).
Violations are EmitError, never silent degradation. The service boundary
(coeffect imports, `provide:<key>.<op>` exports) carries the SAME canonical-ABI
representation the v3 functions tier uses: an `Int` is an i64 value, a `Float`
an f64 value, a `Bool` an i32 value, and every Str/List/record/variant/Opt/Result
an i32 *pointer* into the module's linear memory (`_boundary_wty`). A value
whose wasm width disagrees with its declared service type (a `List` from an
`Int`-declared op) stays refused — a real mismatch, not a silent narrowing.
`@wasm`-bodied externs lower to internal `(func $name …)`. Config blocks (no
instantiation channel), host builtins outside `await Job.run` (e.g. `Map.new` —
the tier has no Map representation), method-time effects, and `Map` at the
boundary are still rejected with a precise reason.

`emit(ir) -> dict[name, wat]` — one WAT module per component, plus a
`functions` module for IR v3 type/function documents.
"""

from __future__ import annotations

import json
import operator
import math
import re
from typing import Any

IR_VERSION = 1

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


#: Every non-byte value slot in linear memory — a record field, a list
#: element, a tagged cell's payload — is this many bytes wide. It used to be 4;
#: `Int` is 64-bit (docs/arithmetic.md), so a slot has to be able to hold an
#: i64. The width is *uniform* rather than per-field: list elements are
#: addressed as `base + 8 * index` by helpers that never see the element type,
#: and a record's field offset has to be computable without walking the
#: preceding fields' types. Pointers and Bools occupy a full slot too — they
#: are zero-extended in (`_slot_store`) and wrapped back out (`_slot_load`), so
#: a slot always holds the same 8 bytes whichever way it is read.
_SLOT = 8

# The List element types `indexOf` can compare on this tier: a Str by its bytes,
# an Int/Int32/Bool by the i64 pattern its slot holds.
_INDEX_OF_ELEMS = ("Str", "Int", "Int32", "Bool")

# The placeholder a confidential witness is framed as instead of the value, when
# the author declared the witness position `Secret[T]`. Must equal
# `revl.taint.REDACTED_SECRET` / `confidential.REDACTED`: it is part of the WAL's
# on-disk contract, and `revl recover` reads it back to refuse a replay it cannot
# honestly perform (src/revl/recovery.py `_has_redacted_arg`) rather than
# addressing the wrong referent and reporting the miss as a clean rollback.
_REDACTED_SECRET = "<redacted:secret>"

# The total, value-returning forms (docs/arithmetic.md): same value as the
# faulting operations where it fits, Err(reason) instead of the fault
# otherwise. `checked_add/sub/mul` answer the overflow; the division forms
# answer a zero divisor too (and the one overflowing quotient).
_CHECKED_ARITH = ("checked_add", "checked_sub", "checked_mul")
#: The Float -> Float builtins of the specified Float math surface
#: (docs/arithmetic.md, "Float math"). All but `round` are one f64 instruction.
_WASM_FLOAT_MATH = ("sqrt", "abs", "floor", "ceil", "round", "trunc",
                    "min", "max")

_CHECKED_DIVS = ("checked_div_trunc", "checked_div_floor",
                 "checked_div_euclid", "checked_mod")
_CHECKED_FORMS = _CHECKED_ARITH + _CHECKED_DIVS
_DIV_ZERO_MSG = "revl: division by zero"
#: The reason an `Int` result does not fit (an overflowing `+`/`-`/`*`, or
#: `Int.MIN / -1` = 2^63, one past Int.MAX). Spelled exactly as the other
#: five tiers spell it: the total forms answer it as a VALUE, where the
#: faulting operations trap.
_INT_OVERFLOW_MSG = "revl: Int overflow"


def _align4(value: int) -> int:
    return (value + 3) & ~3


def _align8(value: int) -> int:
    return (value + 7) & ~7


def _wasm_ty(ty: str | None) -> str:
    """The wasm value type that carries a revl type on this tier.

    `Int` is i64 and `Float` is the native f64 (docs/arithmetic.md: binary64 on
    every tier). Everything else is a Bool (0/1), an Int32, or a
    *linear-memory address*, and wasm32 addressing is 32-bit, so those stay
    i32. This one function is what stops "value" and "pointer" from being
    confused now that they are no longer the same wasm type.
    """
    if ty == "Int":
        return "i64"
    if ty == "Float":
        return "f64"
    return "i32"


def _wat_string(value: str) -> str:
    """Escape a Python string for use as a WAT string literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _uid(tag: str, *parts: str) -> str:
    """The WAT identifier for something named after source names (issue #1756).

    `tag` is a fixed word of this emitter and each part is a revl identifier
    (a provision key, a method, a component, a function, a binding), so none
    of them contains a `.`. Joining with `.` therefore never makes two
    different `(tag, parts)` spell the same identifier, the way joining with
    `_` made `$req_s_x_y` out of both `s.x_y` and `s_x.y`. And no identifier
    built here equals one of the emitter's own fixed helpers (`$alloc`,
    `$int_add`, `$str_concat`, ...), which contain no `.`: a user `fn
    int_add` is `$fn.int_add`.
    """
    return "$" + ".".join((tag,) + parts)


# A realm label is not decoration on this tier: it is a component of the
# capability ADDRESS. `coeffect:<realm>/<key>` is the import module a host binds
# a provider to, and `provide:<realm>/<key>.<method>` is the export name a host
# resolves a provision through, so the label's grammar has to be narrower than a
# general `Str`. Mirrors `revl.parser._REALM_LABEL_RE` — restated here because
# an IR document reaches this emitter through `emit()` without necessarily
# having passed the frontend (`revl compile --from-ir`, a hand-written IR, a
# third-party lowering), and the address grammar is this tier's own invariant.
_REALM_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")

_REALM_LABEL_RULE = ("a realm label must start with an ASCII letter or digit and "
                     "contain only ASCII letters, digits, `.`, `_` or `-`")

# The composed address, after `<prefix>:[<realm>/]<key>[.<method>]`. `:` and `/`
# are the composition's own separators (`coeffect:revl:wal` is the reserved WAL
# channel), `.` joins a provide method. Nothing else may appear: an address that
# does not match this cannot be a name the host resolves by, whatever the WAT
# escaper renders it as.
_CAPABILITY_ADDRESS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*\Z")

# The reserved durable-WAL framing channel (item 322 Slice 2). A first-party
# HOST binding rather than a declared capability, so it is keyed by no realm and
# named in no `requires`; the address check below lets it through by name rather
# than by widening the grammar every other address is held to.
_WAL_IMPORT_MODULE = "coeffect:revl:wal"


def _assert_realm_label(where: str, key: str, realm: str) -> None:
    """Refuse a realm label that cannot be a capability address on this tier.

    A refusal, not a repair. `_wat_string` would render a hostile label as
    *data* — the WAT stays well-formed and the module still assembles — but the
    result is an import module name nobody can bind and an authority address
    nobody wrote on purpose. Escaping is the belt; this is the rule the author
    can see.
    """
    if not isinstance(realm, str) or not _REALM_LABEL_RE.fullmatch(realm):
        raise EmitError(
            f"{where}: key {key!r} names realm {realm!r}, which is not a valid "
            f"capability address on this tier -- {_REALM_LABEL_RULE}. The label "
            f"is part of the `coeffect:<realm>/<key>` import namespace and the "
            f"`provide:<realm>/<key>.<method>` export namespace, so it is an "
            f"authority address, not free text")



def _method_body_steps(steps):
    """Every step of a provide-method body, descending the `if` arms (issue
    #3339 admits a registering step there). A loop body is not descended: a
    registering step is refused under a loop."""
    for step in steps or []:
        yield step
        if step.get("step") == "if":
            yield from _method_body_steps(step.get("then"))
            yield from _method_body_steps(step.get("else"))

class EmitError(ValueError):
    """The IR document cannot be lowered to the wasm tier."""


def _host_body_scanner():
    """The shared host-body scanner (`src/revl/host_body.py`).

    Imported lazily so a standalone `python3 emit.py <ir.json>` keeps working:
    when the emitter runs through the compiler `revl` is importable, and a bare
    script run falls back to the source tree beside this file. The scanner is
    the one place every tier splits an extern body and checks that it cannot
    leave the function it is spliced into (#3130, #3131, #3162, #3164, #3166).
    """
    try:
        from revl.host_body import body_lines, check_host_body
    except ModuleNotFoundError:  # standalone `python3 emit.py`: put src/ on the path
        import pathlib
        import sys as _sys
        src = pathlib.Path(__file__).resolve().parents[2] / "src"
        if src.is_dir() and str(src) not in _sys.path:
            _sys.path.insert(0, str(src))
        from revl.host_body import body_lines, check_host_body
    return body_lines, check_host_body


#: The tiers that DO lower the item-130 subscription protocol, named by the two
#: stream refusals below so a reader is sent somewhere that works. This tier's
#: refusal is correct behaviour and not a gap (design §4.6, §8: wasm has no
#: async host seam and skips `advance`), which is exactly why the list has to
#: stay true: the refusal's only remaining job is to route the author. It read
#: "py, go, rust" while ts and java had both graduated onto the surface, so it
#: was telling two tiers that lower a stream that they do not.
#: `tests/test_stream_reactive.py::test_the_wasm_refusal_names_every_tier_that_
#: lowers_a_stream` holds it to the emitters rather than to this comment.
_STREAM_TIERS = "py, ts, go, java, rust"


def _refuse_required_stream(component: dict, tier: str) -> None:
    """Refuse a component that declares a required `Stream[T]` coeffect on a
    tier that does not lower one (item 130 §6b).

    The reference tier resolves the requirement through the same injection that
    resolves a required service, so the subscription opens on a stream the wiring
    supplied. This tier has no such seam: its requirement resolution is typed
    against a SERVICE, and a `Stream[T]` is not one. Emitting anyway rendered the
    requirement's type as the literal text `Stream[T]` — a name no compiler on
    this tier has — so the failure landed in the host toolchain instead of here.
    Refused by name at the declaration, the same call every other unlowered piece
    of the stream surface makes."""
    for key, svc in (component.get("requires") or {}).items():
        if isinstance(svc, str) and svc.startswith("Stream["):
            raise EmitError(
                "%s requires `%s: %s`, and a required `Stream[T]` coeffect is "
                "not lowered on the %s tier: the stream arrives through the "
                "wiring, and this tier resolves a requirement against a SERVICE. "
                "Acquire the source in the body instead (`let src = effect "
                "Stream.source() undo src.close()`), or try `--backend py` "
                "(item 130 §6b)" % (component.get("name"), key, svc, tier))


def _finite_float(value):
    """The literal's value, refused when a `Float` is not finite (issue #312).

    A non-finite `Float` has no literal spelling in revl and no uniform one
    across the tiers — the host repr renders `inf`, which is an UNBOUND NAME
    in this target's source, not a number. The frontend refuses such a literal
    at the checker (`typecheck._reject_float_literal_range`), so this is the
    backend's own belt: an IR handed straight to the emitter still cannot make
    it print a name nothing binds.
    """
    if isinstance(value, float) and not math.isfinite(value):
        raise EmitError(
            f"non-finite Float literal {value!r} has no representation in this tier")
    return value


# Dispatcher conformance (roadmap item 76a). This file carries THREE
# expression dispatchers — `_ComponentEmitter._lower` (component/method
# bodies; i32-native kinds plus everything the v3 value engine already models,
# delegated through `_DELEGATED`), `_V3Emitter._expr` (pure fn bodies) and
# `_V3Emitter._infer_type` (the fn-body type oracle) — and the sets below
# declare, as data, the IR expression kinds each one must render, plus the
# kinds each one deliberately refuses with a named tier-limit EmitError (never
# the "unknown/unsupported expression kind" fall-through).
# tests/test_expr_dispatcher_conformance.py checks them against the frontend
# schema (src/revl/lower.py: EXPR_KINDS / EXPR_KINDS_FN / EXPR_KINDS_COMPONENT).
#
# The tier's deliberate absences are listed here explicitly, each with a named
# refusal in the emitter: host builtins (`Map`/`Pool`), the Map VALUE type
# (`maplit`, no representation on this tier), arrow values (the module has
# no closures), and optional chaining (`?.`, unwrap with `match`/`??`).
# `req`/`config`/`host`/`instance-get` are component-only and
# position-conditional on this tier (a `req` is usable only as a call target,
# `config` only inside a spawn target template, `instance-get` only in call
# position); the component dispatcher handles those call/template forms and
# the value forms raise the named position refusal. `hole` is refused at the
# document level by the pre-emit walk.
EXPR_DISPATCHERS: dict[str, frozenset[str]] = {
    "component": frozenset({
        "adt", "bin", "builtin", "call", "config", "field", "fn",
        "format", "if", "index", "instance-get", "interp", "len", "list",
        "lit", "match", "name", "record", "record_update", "req", "spawn",
        "un", "var",
    }),
    "fn": frozenset({
        "adt", "bin", "builtin", "call", "field", "if", "index", "interp",
        "len", "list", "lit", "match", "record", "record_update", "un", "var",
    }),
    "fn-infer": frozenset({
        "adt", "bin", "builtin", "call", "field", "if", "index", "interp",
        "len", "list", "lit", "match", "record", "record_update", "un", "var",
    }),
}
EXPR_REFUSED: dict[str, frozenset[str]] = {
    "component": frozenset({
        "arrow",         # no closures on this tier
        "host",          # host builtins: no host surface on this tier
        "maplit",        # the Map value type has no representation here
        "optcall",       # `?.` — unwrap with `match`/`??`
        "optfield",      # `?.` — unwrap with `match`/`??`
    }),
    "fn": frozenset({"arrow", "maplit", "optcall", "optfield"}),
    "fn-infer": frozenset({"arrow", "maplit", "optcall", "optfield"}),
}
# kinds refused at the document level on every position
EXPR_REFUSED_DOCUMENT: frozenset[str] = frozenset({"hole"})


def _is_fn_type(name: object) -> bool:
    """Is this surface type a function type, `(P, ...) -> R`?

    A function type is the one surface spelling that is not `Head[Args]`
    (docs/function-types.md), so it can be recognised without a full parse.
    """
    if not isinstance(name, str) or not name.strip().startswith("("):
        return False
    name = name.strip()
    depth = 0
    for i, ch in enumerate(name):
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
            if depth == 0:
                return name[i + 1:].lstrip().startswith("->")
    return False



def _ident(name: Any, what: str) -> str:
    if not isinstance(name, str) or not IDENT_RE.match(name):
        raise EmitError(f"{what} {name!r} is not a usable identifier")
    return name


def _as_fn_call(node: Any) -> Any:
    """Re-spell a component-site call node (`{kind: call, callee: {kind: var,
    name: N}, args: [...]}`) as the IR `fn` node the renderer emits for it
    (issue #1979, and the same helper every other tier keeps: rust's
    `_Emitter._as_fn_call`, typescript's, go's).

    An extern's declared `compensate` slot is stored in the *pure* dialect —
    it is a declaration, not a site, so it carries a component-style call node
    — while the emitter's `kind == "fn"` branch is what renders a call to a
    top-level `fn`/extern into `(call $fn.<name>)`. Normalising the slot here
    is what makes a declared compensation render through exactly the same path
    as the equivalent SITE-spelled one, so the two are indistinguishable in
    the emitted wat (which is the whole point of the fix: one mechanism, two
    spellings).

    A `fn` node is returned unchanged, so a slot already in that dialect (or a
    non-call expression) passes through."""
    if isinstance(node, dict) and node.get("kind") == "call":
        callee = node.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "var" \
                and isinstance(callee.get("name"), str):
            return {"kind": "fn", "name": callee["name"],
                    "args": node.get("args") or []}
    return node


#: The namespace separator of a qualified provision key (docs/namespacing.md):
#: `acme::greeter` is the key `greeter` provided by the `acme` namespace. It is
#: the *wiring* identity — the IR, G2's one-provider rule, `revl audit` and the
#: dependency queries all compare the qualified string — and this module is the
#: only place that has to spell it in a host namespace.
KEY_NAMESPACE_SEP = "::"


def _key_binding(key: str) -> str:
    """The local binding of a provision key: the part after the last `::`.

    `acme::greeter` binds as `greeter`, which is how the IR spells a call on a
    *required* key inside a body (`{"kind": "req", "name": "greeter"}`) while
    `requires` itself is keyed by `acme::greeter`.
    """
    return key.rsplit(KEY_NAMESPACE_SEP, 1)[-1]


def _provision_key(name: Any, what: str) -> str:
    """Validate a qualified provision key, part by part.

    A qualified key is *already* a legal identifier on this tier, so unlike the
    hosted emitters (py/ts/rust/java/go, which mangle it to a host identifier —
    see docs/namespacing.md "Host identifiers") this tier neither mangles nor
    refuses it: a WAT identifier may contain `:` (`wat2wasm` accepts `$a::b`),
    and the emitter's identifiers are `_uid`-joined with `.`, so
    `$req.acme::greeter.hello` names exactly one key. Nothing here is repaired or
    rewritten — every `::`-part is held to the same identifier grammar an
    unqualified key was always held to (as is the binding of a required key), so
    a key may not smuggle a `.` or a `/` into an address. The grammar itself
    lives in `_ident`, so this tier keeps ONE identifier refusal rather than a
    second copy of it.
    """
    parts = name.split(KEY_NAMESPACE_SEP) if isinstance(name, str) else [name]
    for part in parts:
        _ident(part, what)
    return name


class _ComponentEmitter:
    """A component document -> one WAT module.

    Component/method bodies are i32 at the service boundary, but *inside* the
    module a method may use the same values a v3 `fn` can.  Rather than carry a
    second, poorer expression renderer, this class keeps a `_V3Emitter` as a
    value engine (`self.v3`) and delegates every kind that is not i32-native to
    it, splicing component-only nodes (`req` calls, `config`, `host`) back in
    as pre-lowered WAT.  Anything a delegated body needs — the linear-memory
    helpers, string data, and the top-level `fn`s it calls — is emitted into
    this module, so the component stays self-contained.
    """

    def __init__(self, component: dict, services: dict, ir_version: int = IR_VERSION,
                 types: dict | None = None, functions: list | None = None,
                 externs: list | None = None, is_template: bool = False,
                 spawn_targets: dict | None = None, record: bool = False,
                 peer_keys: frozenset = frozenset()) -> None:
        self.ir = component
        # issue #1601: the keys another component of this composition provides.
        # A required call to one of them crosses into a different module's
        # memory, so only scalars may cross it; a key no component provides is
        # the host's, and a host-provided coeffect is handed the calling fiber,
        # so it can read the caller's memory.
        self.peer_keys = peer_keys
        self.services = services
        self.ir_version = ir_version
        # item 322 Slice 2: durable-WAL record mode. OFF by default and gated at
        # every emission site it touches, so a non-recording component (every
        # existing golden) is byte-identical. When on, each witnessed
        # TRANSACTIONAL registration frames its discharge-descriptor's runtime
        # values out through the `coeffect:revl:wal.record` host import, which
        # the driver drains into the durable host WAL.
        self.record = record
        # per-component 0-based WAL sequence for witnessed transactional
        # registrations, in registration order (the seq recover keys off).
        self._record_seq = 0
        # set once the component actually emits a record framing call, so
        # `_module` pulls the record import + a linear memory in only then.
        self._needs_record_import = False
        self.name = _ident(component.get("name"), "component name")
        # A spawn target is a *template* (docs/design-v2-instances.md): a runtime
        # instance, never a static composition member. It alone may carry a
        # `config { }` block — the fields cross the instantiation-config channel
        # (the runtime binds each to a `config:<field>` import at spawn time),
        # which is exactly the gap "no config channel yet" used to reject.
        self.is_template = is_template
        # field -> declared type, for a template's own `config.<field>` reads.
        self.config_fields: dict[str, str] = {}
        for field in component.get("config") or []:
            self.config_fields[_ident(field.get("name"), f"{self.name}: config field")] = \
                field.get("type")
        if component.get("config") and not is_template:
            # A statically composed component with admission-time config still
            # has no channel on this tier — only a spawn target's config flows.
            raise EmitError(
                f"{self.name}: config blocks are not lowerable — the "
                f"cordis-wasm runtime has no instantiation-config channel yet "
                f"(a spawn *target* is the exception: its config crosses the "
                f"spawn boundary)"
            )
        # every component's declared config shape (field, type), in order — so a
        # `spawn <Target>` can pass its config positionally, in the target's
        # declared field order, matching the runtime's `register_template` order.
        self.spawn_targets: dict[str, list[tuple[str, str]]] = spawn_targets or {}
        # instance-parametric imports minted while lowering (rendered in _module)
        self.config_imports: dict[str, str] = {}   # field -> result wasm type
        self.spawn_imports: dict[str, list[str]] = {}  # template -> param wtys
        # (component, key, op) -> (param wasm types, result wasm type or None):
        # the instance-accessor ABI — reading a provision back through a spawn
        # handle. Each resolves `key` in THAT instance's realm (B3), the private
        # local realm the matching `spawn` isolated the key into.
        self.instance_imports: dict[tuple[str, str, str], tuple[list[str | None], str | None]] = {}
        self.uses_dispose = False
        self.requires = component.get("requires") or {}
        # local binding -> qualified key. A `req` node carries only the BINDING
        # (`acme::greeter` is written `greeter.hello(..)` in a body), while
        # `requires`/`routes`/`isolate`/`intercept`, the import address
        # (`coeffect:<key>`) and the provider's export (`provide:<key>.<op>`) are
        # all keyed by the QUALIFIED key. Resolving the binding here is what
        # makes a consumer name the same key its provider exports, instead of
        # silently importing `coeffect:greeter` and never resolving. Unqualified
        # keys map to themselves, so such a module is byte-identical to before.
        # Two distinct required keys that bind to the same name cannot reach
        # here: the frontend already refuses a duplicate requirement binding
        # (`src/revl/lower.py`, "duplicate requirement name"), so this is a map
        # and not a table plus a collision check.
        self.req_keys: dict[str, str] = {
            _key_binding(_key): _key for _key in self.requires}
        _refuse_required_stream(component, "wasm")
        self.provides = component.get("provides") or {}
        self.isolate = component.get("isolate") or {}
        self.intercept = component.get("intercept") or {}
        for key in self.isolate:
            if key not in self.requires and key not in self.provides:
                raise EmitError(f"{self.name}: isolate key {key!r} is not declared")
            realm = self.isolate[key]
            if not isinstance(realm, str) or not realm:
                raise EmitError(f"{self.name}: isolate key {key!r} has a non-static realm {realm!r}")
            _assert_realm_label(self.name, key, realm)
        for key in self.intercept:
            if key not in self.requires:
                raise EmitError(f"{self.name}: intercept key {key!r} is not a requirement")
            try:
                json.dumps(self.intercept[key], sort_keys=True)
            except (TypeError, ValueError) as exc:
                raise EmitError(f"{self.name}: intercept metadata for {key!r} is not JSON: {exc}")
        # (key, op) -> (param wasm types, result wasm type or None) — the
        # coeffect import's ABI, one width per declared param/return.
        self.imports: dict[tuple[str, str], tuple[list[str | None], str | None]] = {}
        # item 173: per-tier emitted-body routing. A routed require (item 162's
        # `routes` IR: key -> {"realms": [...], "strategy": ...}) fans a key out
        # across N NAMED worker realms. This tier is FIRST-PARTY — the runtime
        # liveness primitive lives in cordis-wasm's substrate (`route:<key>`), so
        # the emitted body routes on wasm exactly like py/ts/rust. A routed key
        # is NOT a plain `coeffect:<key>` import (it has no single-realm
        # provider); its calls go through generated selector + dispatch helpers
        # that re-resolve the live per-realm handle on every call (reactive
        # failover from the emitted body). Empty for every routes-less program,
        # so such a program emits BYTE-IDENTICALLY to before this item.
        self.routes: dict[str, dict] = component.get("routes") or {}
        for key, route in self.routes.items():
            if key not in self.requires:
                raise EmitError(
                    f"{self.name}: routed key {key!r} is not a requirement")
            realms = route.get("realms") or []
            if not realms:
                raise EmitError(
                    f"{self.name}: routed key {key!r} names no realms")
            # the substrate resolves `route:<key>.<op>(index, …)` to
            # `realms[index] + "/" + key` — the SAME address space the plain
            # coeffect imports live in, so a routed realm is held to the same
            # grammar as an isolated one.
            for realm in realms:
                _assert_realm_label(self.name, key, realm)
        # routed (key, op) -> (param wasm types, result wasm type or None): the
        # `route:<key>.<op>` dispatch ABI, kept out of `self.imports` so no plain
        # coeffect import is emitted for a routed key.
        self.route_imports: dict[tuple[str, str], tuple[list[str | None], str | None]] = {}
        # routed key -> ordered ops its body calls (drives helper + import gen);
        # only keys actually called emit any route machinery.
        self.route_ops: dict[str, list[str]] = {}
        self.globals: list[tuple[str, str]] = []   # (name, wasm type)
        self.uses_job = False
        # job name -> interned i32 id (see _job_id)
        self.job_names: dict[str, int] = {}
        # the value engine: the *same* renderer the v3 `fn` tier uses
        self.v3 = _V3Emitter(types or {}, functions or [], externs or [], [])
        self.externs = {ext.get("name"): ext for ext in (externs or [])}
        # item 243 Slice 2b (docs/design/teardown-contract.md): witnessed
        # externs by name, so an acquisition step can be recognised as a
        # TRANSACTIONAL effect and register the extern's own DECLARED undo
        # (never a site-spelled one) into the accumulator. Absent/empty for
        # every program with no witnessed extern, so their emission is
        # unaffected by this table's existence.
        self.witnessed = {
            ext["name"]: ext for ext in (externs or [])
            if ext.get("class") == "witnessed"
        }
        # item 324 (docs/design/243-witnessed-externs.md, the wasm half of item
        # 318's provide-method witnessed position): the distinct `witnessed`
        # externs this component's PROVIDE-METHOD bodies acquire per tool call,
        # in first-seen order. A method-body witnessed effect fires per request,
        # an unbounded number of times, so — unlike the activation body's
        # fixed, compile-time-static accumulator — its inverses live in a
        # RUNTIME accumulator (`$__mw_head`, a linked list in linear memory) and
        # each entry carries an `undo_id` index into this list so the abort
        # drain dispatches to the right declared inverse. Empty for every
        # program with no method-body witnessed effect, so the whole runtime
        # accumulator (global, `abort`/`mw_live` exports, drain code) is gated
        # off and such a program emits BYTE-IDENTICALLY to before this slice.
        self.method_witnessed_externs: list[dict] = []
        # issue #1979 (item 254's emission slot, the last tier to get it):
        # emission externs that DECLARE their own `compensate`, by name — the
        # wasm half of the `compensated` table every other tier already keeps
        # (backends/rust/emit.py's `_compensated_table`, backends/typescript/
        # emit.py's `self.compensated`, backends/python/emit.py's). #1511 and
        # #1592 landed that table for ts/go/rust/java; this tier registered
        # NEITHER the declared compensation NOR a refusal for it, so an
        # `emit` crossing one of these dropped it silently. Absent/empty for
        # every program with no such extern, so their emission is unaffected
        # by this table's existence.
        self.compensated = {
            ext["name"]: ext for ext in (externs or [])
            if ext.get("class") == "emission" and ext.get("compensate") is not None
        }
        # issue #1979 (the runtime half, mirroring item 324 above): the
        # distinct compensated externs this component's PROVIDE-METHOD bodies
        # cross per tool call, in first-seen order. A method-body `emit` fires
        # per request, an unbounded number of times, so — unlike the activation
        # body's fixed, compile-time-static accumulator — its compensations
        # live in a RUNTIME accumulator (`$__mc_head`, a linked list in linear
        # memory) and each entry carries a `comp_id` index into this list so
        # the abort drain dispatches to the right declared compensation. Empty
        # for every program with no method-body `emit` of a compensated
        # extern, so the whole runtime accumulator (globals, the drain code,
        # the `$__mc_dcell` scratch local) is gated off and such a program
        # emits BYTE-IDENTICALLY to before this fix.
        self.method_compensated_externs: list[dict] = []
        #: the v3-dialect node of each participant's declared compensation, by
        #: extern name (`_method_comp_id` fills this in; the drain renders them)
        self.method_comp_nodes: dict[str, Any] = {}
        self.fn_by_name = {fn.get("name"): fn for fn in (functions or [])}
        self.needed_fns: list[str] = []   # top-level fns this component calls
        self.needed_externs: list[str] = []  # @wasm externs this component calls
        self.uses_v3 = False              # a delegated expression was lowered
        self.extra_locals: set[str] = set()  # v3 scratch locals for one method
        self.func_uses_v3 = False
        self.activation_locals: list[str] = []
        # a rich type (Str/List/record/variant/Opt/Result) crossed the service
        # boundary as a linear-memory pointer, so the module has to export a
        # memory even when its own body allocates nothing (an identity
        # `fn f(x: Str) -> Str = x` just forwards a pointer the host owns).
        self.boundary_uses_memory = False

    # -- v2 realms -----------------------------------------------------------

    def _scoped_key(self, key: str) -> str:
        realm = self.isolate.get(key)
        return f"{realm}/{key}" if realm else key

    def _import_module(self, key: str) -> str:
        return f"coeffect:{self._scoped_key(key)}"

    def _provide_prefix(self, key: str) -> str:
        return f"provide:{self._scoped_key(key)}"

    def _realm_sections(self) -> list[str]:
        """Document realm placement and intercept metadata.

        The substrate has no realm registry, but its coeffect table is keyed
        by the import/export namespace itself, so ``tenant_a/kv`` and
        ``tenant_b/kv`` are distinct providers to the runtime.  Intercept
        metadata is advisory: a host can read it from the custom section and
        enforce quotas/ACLs without touching provider or consumer.
        """
        lines: list[str] = []
        if self.isolate or self.intercept:
            lines.append("  ;; realms are advisory on this tier: isolate is the")
            lines.append("  ;; import/export namespace, intercept metadata is the")
            lines.append("  ;; revl:intercept custom section (host-enforced, if present).")
        if self.isolate:
            payload = _wat_string(json.dumps(self.isolate, sort_keys=True))
            lines.append(f'  (@custom "revl:isolate" "{payload}")')
        if self.intercept:
            payload = _wat_string(json.dumps(self.intercept, sort_keys=True))
            lines.append(f'  (@custom "revl:intercept" "{payload}")')
        # item 173: the routed-require map the substrate reads at plug/spawn to
        # resolve `route:<key>.<op>(index, …)` -> `realms[index] + "/" + key`
        # strictly in that one realm. Only the ordered realm labels are load-
        # bearing for the runtime (strategy is the emitted body's own concern),
        # but the whole entry is carried so the section is self-describing.
        # Emitted only when the component actually routes, so a routes-less
        # program's custom sections are byte-identical to before.
        if self.routes:
            payload = _wat_string(json.dumps(self.routes, sort_keys=True))
            lines.append(f'  (@custom "revl:routes" "{payload}")')
        return lines

    def _teardown_section(self, abort_chain: list[dict[str, Any]],
                          phase1_count: int) -> list[str]:
        """The `revl:teardown` custom section (item 243 Slice 2b): a STATIC,
        compile-time index of every activation-registered `transactional`/
        `compensation` entry, by registration seq, KIND, and DISPATCH
        position (its index in `abort_chain`, i.e. the `$__dstep` value
        `deactivate_step` sees it at on an abort) — a first-party host driver
        needs the dispatch position, not just the seq, to tell a Phase-1
        `transactional` trap (`restore-residue`) from a Phase-1 `bracket`
        trap (`bracket-fault`, contract-grade) apart at the SAME call site,
        since brackets carry no seq of their own here (see below).

        This is the honest ceiling of a "WAL descriptor" on this tier, stated
        plainly rather than faked: the contract's full descriptor (docs/design/
        teardown-contract.md "WAL descriptor") captures runtime ARGUMENT/
        WITNESS VALUES at registration, durable enough for `revl recover` to
        re-issue after a crash. Those values live in this component's own
        linear memory at runtime; the wasm tier's teardown accumulator is
        compiled state with "zero host bookkeeping" (backends/wasm/README.md),
        not a host-tracked object graph, so there is no channel here that
        durably persists a runtime value without a host choosing to add one.
        What compile time DOES know — which entries exist, their seq, kind and
        dispatch position — is exactly what a host wanting to build a real WAL
        on this tier needs as its starting index; this section is that index,
        not a claim of durability this tier does not carry. Absent for every
        component with no transactional/compensation entry, so its emission is
        unaffected by this section's existence.
        """
        descriptors = [
            {"seq": entry["index"], "entry": entry["kind"], "dispatch": k}
            for k, entry in enumerate(abort_chain)
            if entry["kind"] in ("transactional", "compensation")
        ]
        if not descriptors:
            return []
        # phase1Count/phase2Count locate the `deactivate_step` dispatch split
        # a first-party host driver needs to arm epoch/fuel around ONLY the
        # Phase-2 (compensation) calls — the K-order is always [bracket +
        # transactional, LIFO][compensation, LIFO]. `phase1Count` is passed
        # in (the caller already knows it from building `abort_chain`);
        # `phase2Count` is the remainder.
        phase2_count = len(abort_chain) - phase1_count
        doc = {
            "record": "discharge-descriptor",
            "entries": descriptors,
            "phase1Count": phase1_count,
            "phase2Count": phase2_count,
        }
        payload = _wat_string(json.dumps(doc, sort_keys=True))
        return [f'  (@custom "revl:teardown" "{payload}")']

    # -- service boundary widths ---------------------------------------------

    def _boundary_wty(self, ty: str | None, where: str) -> str | None:
        """The wasm ABI type a service param/return of declared type `ty` uses.

        This is the whole port: the v3 functions tier already lowers
        Str/List/record/variant/Opt/Result through a canonical-ABI linear-memory
        representation, so the service boundary carries the SAME representation —
        `Int` is an i64 value, `Float` an f64 value, `Bool` an i32 value, and
        every compound type an i32 *pointer* into the module's memory. Anything
        the v3 value model has no representation for (`Map`, function types) is
        refused here by `_check_type` — a genuine boundary, not a silent
        narrowing. `None`/`Unit` means the slot is absent (a void operation, no
        param/result).
        """
        if _is_unit_type(ty):
            return None
        # `_check_type` is the v3 tier's single lowerability gate: it accepts
        # Int/Int32/Float/Bool/Str/Bytes/List/record/variant/Opt/Result and
        # refuses Map and function types with a named reason.
        self.v3._check_type(ty, where)
        if not _is_scalar_type(ty):
            self.boundary_uses_memory = True
        return _wasm_ty(ty)

    # -- service lookup ------------------------------------------------------

    def _op_spec(self, key: str, op: str, where: str) -> tuple[list[str | None], str | None]:
        """Resolve a coeffect op, registering its import ABI.

        Returns the declared (param types, return type) — the revl types, so a
        call site can width-check each argument and carry the result's type. The
        wasm widths of those types are stored in ``self.imports`` for the import
        section to render.
        """
        service_name = self.requires.get(key)
        service = self.services.get(service_name)
        if service is None:
            raise EmitError(f"{where}: req {key!r} is not declared in requires")
        spec = (service.get("methods") or {}).get(op)
        if spec is None:
            raise EmitError(f"{where}: {key}.{op} is not a method of {service_name}")
        param_types = [param.get("type") for param in spec.get("params") or []]
        return_type = spec.get("returns")
        if key in self.peer_keys:
            _refuse_cross_module_compound(key, op, param_types, return_type, where)
        param_wtys = [
            self._boundary_wty(pty, f"{where}: {key}.{op} param {i}")
            for i, pty in enumerate(param_types)
        ]
        result_wty = self._boundary_wty(return_type, f"{where}: {key}.{op} return")
        self.imports[(key, op)] = (param_wtys, result_wty)
        return param_types, return_type

    def _route_op_spec(self, key: str, op: str, where: str) -> tuple[list[str | None], str | None]:
        """Resolve a routed coeffect op (item 173), registering its `route:`
        dispatch ABI instead of a plain `coeffect:` import.

        A routed require carries no single-realm provider, so its op resolves
        strictly per named realm through the substrate's `route:<key>` primitive.
        Only SCALAR (Int/Bool/Float) params/returns cross this tier's routed boundary:
        a Str/List/record pointer is an offset into the CALLER's linear memory,
        which the provider in another realm (another instance, another memory)
        cannot read — the same physical boundary the scalar coeffect boundary
        already draws, tightened here because the two sides never share memory.
        """
        service_name = self.requires.get(key)
        service = self.services.get(service_name)
        if service is None:
            raise EmitError(f"{where}: req {key!r} is not declared in requires")
        spec = (service.get("methods") or {}).get(op)
        if spec is None:
            raise EmitError(f"{where}: {key}.{op} is not a method of {service_name}")
        param_types = [param.get("type") for param in spec.get("params") or []]
        return_type = spec.get("returns")
        for i, pty in enumerate(param_types):
            if not _is_scalar_type(pty):
                raise EmitError(
                    f"{where}: routed op {key}.{op} param {i} is {pty!r} — only "
                    f"scalar (Int/Bool/Float) values cross a routed require on this "
                    f"tier; a pointer would name the caller's memory, not the "
                    f"cross-realm provider's (use a hosted backend)")
        if return_type is not None and not _is_scalar_type(return_type):
            raise EmitError(
                f"{where}: routed op {key}.{op} returns {return_type!r} — only "
                f"scalar (Int/Bool/Float) values cross a routed require on this tier "
                f"(use a hosted backend for a compound routed result)")
        param_wtys = [_wasm_ty(pty) for pty in param_types]
        result_wty = _wasm_ty(return_type) if return_type is not None else None
        self.route_imports[(key, op)] = (param_wtys, result_wty)
        if op not in self.route_ops.setdefault(key, []):
            self.route_ops[key].append(op)
        return param_types, return_type

    def _provide_routed(self, where: str) -> list[str]:
        """item 173 + item 449 (G2): a routed provided key is realized by the
        emitted routing body, never by a hand-written `provide <key>` step.

        For each key this component both routes and re-provides, emit one
        `provide:<key>.<op>` export per method of the routed service whose whole
        body is a call to the generated `$route_<key>_<op>` wrapper: that
        wrapper's `$route_select_<key>` picks a LIVE realm (re-probing
        `route:<key>.live` on every call, so a withdrawn realm drops out —
        reactive failover, and a trap once every realm has withdrawn) and
        `route:<key>.<op>` forwards the call to that one realm's provider.

        Emitted per routed KEY, not per routed CALL: the component's routing is
        its body, so a routes-only Router (header `provides <key>`, no `provide`
        step — the sanctioned item-449 shape) still provides the bare key. The
        rejected alternative is a module with no `provide` export at all, which
        the runtime reads as a Router that provides nothing: the routed key never
        reaches the bare table (G2: exactly one provider downstream) and every
        routed call fails. Mirrors rust's `_emit_router_struct` handle and the
        go/java router bodies, both emitted for every routed key.
        """
        funcs: list[str] = []
        for key in sorted(self.routes):
            service_name = self.requires.get(key)
            # a routed require the component does not re-provide has no bare key
            # to realize: its calls go through the caller-side helpers alone
            if service_name is None or self.provides.get(key) != service_name:
                continue
            service = self.services.get(service_name) or {}
            for op in sorted(service.get("methods") or {}):
                param_types, return_type = self._route_op_spec(key, op, where)
                wtys = [_wasm_ty(pty) for pty in param_types]
                decl = " ".join(f"(param $p{i} {w})" for i, w in enumerate(wtys))
                head = (f'  (func (export '
                        f'"{_wat_string(self._provide_prefix(key) + "." + op)}")')
                if decl:
                    head += f" {decl}"
                if return_type is not None:
                    head += f" (result {_wasm_ty(return_type)})"
                args = "".join(f" (local.get $p{i})" for i in range(len(wtys)))
                funcs.append(f"{head}\n    (call {_uid('route', key, op)}{args}))")
        return funcs

    def _route_helpers(self) -> list[str]:
        """item 173: the emitted realization of a routed require on cordis-wasm,
        mirroring src/revl/run.py::_Router and the rust `_emit_router_struct`.

        Per routed key actually called: a `$route_select_<key>` that picks a
        LIVE realm index by the recorded strategy (re-checking liveness through
        the substrate's `route:<key>.live` on every call, so a withdrawn realm
        drops out — reactive failover), and a `$route_<key>_<op>` dispatch
        wrapper per op that forwards strictly to that one realm's provider via
        `route:<key>.<op>(index, args…)`. The wrapper holds no handle; the
        re-resolution IS the failover. Emits nothing for a routes-less program.
        """
        funcs: list[str] = []
        for key in sorted(self.route_ops):
            realms = self.routes[key].get("realms") or []
            n = len(realms)
            strategy = self.routes[key].get("strategy") or "round_robin"
            live = _uid("route_live", key)
            if strategy == "least_loaded":
                for i in range(n):
                    self.globals.append((_uid("route_served", key, str(i)), "i32"))
                sel = [
                    f"  (func {_uid('route_select', key)} (result i32)"
                    f" (local $best i32) (local $bc i32) (local $c i32)",
                    "    (local.set $best (i32.const -1))",
                ]
                for i in range(n):
                    served = _uid("route_served", key, str(i))
                    sel.append(
                        f"    (if (call {live} (i32.const {i})) (then\n"
                        f"      (local.set $c (global.get {served}))\n"
                        f"      (if (i32.or (i32.eq (local.get $best) (i32.const -1))"
                        f" (i32.lt_u (local.get $c) (local.get $bc)))\n"
                        f"        (then (local.set $best (i32.const {i}))"
                        f" (local.set $bc (local.get $c))))))")
                sel.append("    (if (i32.eq (local.get $best) (i32.const -1)) (then (unreachable)))")
                for i in range(n):
                    served = _uid("route_served", key, str(i))
                    sel.append(
                        f"    (if (i32.eq (local.get $best) (i32.const {i}))"
                        f" (then (global.set {served}"
                        f" (i32.add (global.get {served}) (i32.const 1)))))")
                sel.append("    (local.get $best))")
                funcs.append("\n".join(sel))
            else:  # round_robin (the default when strategy is omitted)
                cursor = _uid("route_cursor", key)
                self.globals.append((cursor, "i32"))
                funcs.append("\n".join([
                    f"  (func {_uid('route_select', key)} (result i32)"
                    f" (local $off i32) (local $cand i32)",
                    "    (local.set $off (i32.const 0))",
                    "    (loop $scan",
                    f"      (local.set $cand (i32.rem_u"
                    f" (i32.add (global.get {cursor}) (local.get $off))"
                    f" (i32.const {n})))",
                    f"      (if (i32.eq (call {live} (local.get $cand)) (i32.const 1)) (then",
                    f"        (global.set {cursor} (i32.rem_u"
                    f" (i32.add (local.get $cand) (i32.const 1)) (i32.const {n})))",
                    "        (return (local.get $cand))))",
                    "      (local.set $off (i32.add (local.get $off) (i32.const 1)))",
                    f"      (br_if $scan (i32.lt_u (local.get $off) (i32.const {n}))))",
                    "    (unreachable))",
                ]))
            for op in self.route_ops[key]:
                param_wtys, result_wty = self.route_imports[(key, op)]
                decl = " ".join(f"(param $p{i} {w})" for i, w in enumerate(param_wtys))
                head = f"  (func {_uid('route', key, op)}"
                if decl:
                    head += f" {decl}"
                if result_wty:
                    head += f" (result {result_wty})"
                fwd_args = " ".join(f"(local.get $p{i})" for i in range(len(param_wtys)))
                disp = _uid("route_disp", key, op)
                inner = (f"(call {disp} (call {_uid('route_select', key)}) {fwd_args})"
                         if fwd_args else
                         f"(call {disp} (call {_uid('route_select', key)}))")
                funcs.append(f"{head}\n    {inner})")
        return funcs

    # -- expressions ---------------------------------------------------------

    #: kinds the component path lowers itself, straight to i32 instructions.
    #: everything else that is a real expression goes to the v3 value engine.
    _DELEGATED = frozenset({
        "if", "fn", "list", "record", "record_update", "field", "index",
        "builtin", "len", "adt", "match", "interp", "format", "arrow", "var",
    })

    def _expr(self, node: Any, scope: dict[str, str], where: str,
              types: dict[str, str | None] | None = None) -> tuple[str, bool]:
        """Returns (wat, has_result) — the i32 view used by activation steps."""
        value = self._lower(node, scope, types if types is not None else {}, where)
        return value.wat, not _is_unit_type(value.ty)

    def _lower(self, node: Any, scope: dict[str, str],
               types: dict[str, str | None], where: str) -> _E:
        """Lower one expression, carrying the value's revl type.

        i32-native kinds are emitted here; anything the v3 `fn` renderer
        already models is delegated to it (`_delegate`) so the two paths agree
        by construction instead of by duplication.
        """
        if not isinstance(node, dict) or "kind" not in node:
            raise EmitError(f"{where}: malformed expression {node!r}")
        kind = node["kind"]
        if kind == "lit":
            value = node.get("value")
            if isinstance(value, int) and not isinstance(value, bool):
                return _E(f"(i64.const {value})", "Int")
            # Bool/Str literals are in-module values: the engine owns them
            return self._delegate(node, scope, types, where)
        if kind == "name":
            name = _ident(node.get("id"), f"{where}: name")
            slot = scope.get(name)
            if slot is None:
                raise EmitError(f"{where}: unbound name {name!r}")
            return _E(slot, types.get(name, "Int"))
        if kind == "req":
            raise EmitError(f"{where}: a required service is only usable as a call target")
        if kind == "spawn":
            return self._lower_spawn(node, scope, types, where)
        if kind == "instance-get":
            # `s.<key>` in a value position (not `s.<key>.method(..)`) would be a
            # bare *service* value; a service is not a scalar this tier can carry
            # in a local — only the call form `s.<key>.method(..)` lowers, which
            # is intercepted at the enclosing `call` node.
            raise EmitError(
                f"{where}: a spawn handle's provision `{node.get('key')}` is a "
                f"service, not a value on this tier — call a method on it "
                f"(`s.{node.get('key')}.method(..)`), don't bind it")
        if kind == "call":
            if node.get("callee") is not None:
                # the frontend spells `Some(x)` (and other builtin
                # constructors) in the v3 dialect even inside a component
                # body — callee-shaped, not req-shaped
                return self._delegate(node, scope, types, where)
            target = node.get("target") or {}
            # `<handle>.dispose()` — the one method a spawn handle carries: the
            # acquisition's inverse (and the request-scoped reclaim when it
            # appears in a provide-method body). It lowers to the runtime's
            # `dispose` host op, taking the i32 handle the spawn returned.
            if node.get("method") == "dispose" and target.get("kind") == "name":
                hname = _ident(target.get("id"), f"{where}: dispose target")
                slot = scope.get(hname)
                if slot is None:
                    raise EmitError(f"{where}: unbound spawn handle {hname!r}")
                if node.get("args"):
                    raise EmitError(f"{where}: dispose() takes no arguments")
                self.uses_dispose = True
                # i32 result (a disposal status the runtime returns); the handle
                # itself is an i32 instance id.
                return _E(f"(call $dispose_instance {slot})", "Bool")
            if target.get("kind") == "instance-get":
                # `s.<key>.method(..)` — reading a provision back through a spawn
                # handle (docs/design-v2-instances.md "Instance accessor").
                return self._lower_instance_get_call(node, target, scope, types, where)
            if target.get("kind") != "req":
                raise EmitError(
                    f"{where}: scalar values have no methods — only calls on "
                    f"required services are lowerable on this tier"
                )
            # a required call names the key by its local BINDING (`acme::greeter`
            # is called `greeter.hello(..)`); the import address, the WAT
            # identifier and the provider's export all name the QUALIFIED key,
            # so resolve the binding to it here and nowhere else.
            binding = _ident(target.get("name"), f"{where}: req")
            key = self.req_keys.get(binding, binding)
            op = _ident(node.get("method"), f"{where}: method")
            # item 173: a routed require resolves per named realm through the
            # generated selector + `route:<key>` dispatch, never a single
            # `coeffect:<key>` handle.
            routed = key in self.routes
            param_types, return_type = (
                self._route_op_spec(key, op, where) if routed
                else self._op_spec(key, op, where))
            args = node.get("args") or []
            if len(args) != len(param_types):
                raise EmitError(f"{where}: {key}.{op} takes {len(param_types)} argument(s)")
            parts = []
            for arg, ptype in zip(args, param_types):
                value = self._lower(arg, scope, types, where)
                if _is_unit_type(value.ty):
                    raise EmitError(f"{where}: void expression used as an argument")
                # ABI-width agreement: a rich type crosses as a pointer when the
                # declared param is that rich type, but a value whose wasm width
                # disagrees with the declared param (a List where the op is
                # declared over Int) is a real mismatch and stays refused.
                if _wasm_ty(value.ty) != _wasm_ty(ptype):
                    raise EmitError(
                        f"{where}: a {value.ty!r} argument cannot cross this tier's "
                        f"scalar coeffect boundary — {key}.{op} is declared over "
                        f"{ptype!r}; keep compound values inside the module"
                    )
                parts.append(value.wat)
            if routed:
                # the selector picks a live realm index (round-robin cursor /
                # least-loaded served count), then the dispatch import forwards
                # `op` strictly to that one realm's provider. Selection is the
                # FIRST operand so its cursor/served side effect runs before the
                # args, matching the single-shot select rust does per call.
                fn = _uid("route", key, op)
                call = (f"(call {fn} {' '.join(parts)})" if parts
                        else f"(call {fn})")
                return _E(call, return_type)
            call = (f"(call {_uid('req', key, op)} {' '.join(parts)})" if parts
                    else f"(call {_uid('req', key, op)})")
            return _E(call, return_type)
        if kind == "config":
            # A template reads its own `config { }` fields through the
            # instantiation-config channel: each field is an import the runtime
            # binds to the value the spawner passed. Only a spawn *target* has
            # config here, so a config read outside one is still refused.
            field = node.get("field")
            if not self.is_template or field not in self.config_fields:
                raise EmitError(f"{where}: config is not available on this tier")
            fty = self.config_fields[field]
            # The config channel passes a *value* (the runtime returns it from
            # the `config:<field>` import). A rich type would cross as a pointer
            # into memory the instance does not own — a genuine tier boundary,
            # the same one the scalar coeffect boundary draws.
            if not _is_scalar_type(fty):
                raise EmitError(
                    f"{where}: config field {field!r} is {fty!r} — only scalar "
                    f"config (Int/Bool/Float) crosses the spawn boundary on this tier; "
                    f"a Str/record/List config value would cross as a pointer into "
                    f"memory the instance does not own (use a hosted backend)")
            self.config_imports[field] = _wasm_ty(fty)
            return _E(f"(call {_uid('config', field)})", fty)
        if kind == "host":
            fn = node.get("fn") or ""
            if fn.startswith("Stream."):
                # item 130: the stream provider host. A stream subscription
                # suspends a fiber (its `next` awaits an item raced against a
                # cancel token); this tier awaits only `Job.run(name)` and has no
                # async host seam for a stream, so refuse honestly — the same
                # shape as the awaited-step and `advance` refusals.
                raise EmitError(
                    f"{where}: `{fn}` opens a stream; a stream subscription "
                    f"suspends a fiber, but this tier awaits only `Job.run(name)` "
                    f"— streams live on the tiers that lower the subscription "
                    f"protocol ({_STREAM_TIERS}); try `--backend py`"
                )
            raise EmitError(
                f"{where}: host builtin {node.get('fn')!r} is not available on "
                f"the cordis-wasm tier — express state through coeffects instead"
            )
        if kind in ("bin", "un"):
            # pure scalar arithmetic/comparison inside a component or method
            # body — this tier's native shape, and what a method that names an
            # intermediate is usually doing (tests/test_cross_tier.py).
            # Operators this path has no instruction for (`??`, Str `+`,
            # Str `==`) are the engine's: it knows the operand types.
            return self._scalar_operator(node, scope, types, where)
        if kind in self._DELEGATED:
            return self._delegate(node, scope, types, where)
        if kind == "maplit":
            raise EmitError(
                f"{where}: the Map value type is not lowerable on this tier yet — "
                "no representation here; use a hosted backend")
        if kind in ("optfield", "optcall"):
            raise EmitError(
                f"{where}: optional chaining (`?.`) is not yet lowerable on the "
                f"wasm tier ({kind!r}) — unwrap with `match` or `??` for now")
        raise EmitError(f"{where}: unknown expression kind {kind!r}")

    def _lower_spawn(self, node: Any, scope: dict[str, str],
                     types: dict[str, str | None], where: str) -> "_E":
        """Lower a `spawn <Target> with { .. }` acquisition (the frozen IR of
        docs/design-v2-instances.md) to the runtime's `spawn` host op.

        The target is a template — its module is registered with the runtime,
        never statically composed. Spawning plugs a fresh instance of it into a
        FRESH LOCAL realm (each provided key isolated per-instance, disjoint by
        construction) as its own nested teardown scope, and returns the i32
        handle the spawner names in `undo` / reaches its instance through. The
        config crosses positionally, in the target's declared field order, which
        is the order the runtime's `register_template` records — so the
        `config:<field>` imports on the instance bind to the right values.
        """
        target = node.get("component")
        if not isinstance(target, str) or not target.isidentifier():
            raise EmitError(f"{where}: bad spawn target {target!r}")
        if target not in self.spawn_targets:
            raise EmitError(f"{where}: spawn target {target!r} is not a component")
        fields = self.spawn_targets[target]           # [(name, type), ...] in order
        supplied = node.get("config") or {}
        unknown = set(supplied) - {f for f, _ in fields}
        if unknown:
            raise EmitError(f"{where}: spawn {target} has no config field {sorted(unknown)[0]!r}")
        args_wat: list[str] = []
        param_wtys: list[str] = []
        for fname, ftype in fields:
            if fname not in supplied:
                raise EmitError(f"{where}: spawn {target} is missing config field {fname!r}")
            # config crosses by value; a rich (pointer) type is a genuine tier
            # boundary, refused symmetrically with the template's own config read.
            if not _is_scalar_type(ftype):
                raise EmitError(
                    f"{where}: spawn {target}.{fname} is {ftype!r} — only scalar "
                    f"config (Int/Bool/Float) crosses the spawn boundary on this tier")
            wty = _wasm_ty(ftype)
            value = self._lower(supplied[fname], scope, types, where)
            if _wasm_ty(value.ty) != wty:
                raise EmitError(
                    f"{where}: spawn {target}.{fname} expects {ftype!r} but got a "
                    f"{value.ty!r} value — config crosses this tier's scalar boundary")
            args_wat.append(value.wat)
            param_wtys.append(wty)
        self.spawn_imports[target] = param_wtys
        call = f"(call {_uid('spawn', target)} {' '.join(args_wat)})".replace("  ", " ")
        # the handle is a host-frontier instance id (i32); `Instance[T]` is
        # advisory and never Int, so _wasm_ty carries it as i32.
        return _E(call, f"Instance[{target}]")

    def _lower_instance_get_call(self, node: Any, get: dict, scope: dict[str, str],
                                 types: dict[str, str | None], where: str) -> "_E":
        """Lower `s.<key>.method(..)` — a provision read through a spawn handle
        (the frozen `instance-get` IR node, docs/design-v2-instances.md).

        `get` is the `instance-get` node: it carries the handle expr (`target`),
        the target `component`, the provided `key`, and the frozen `service`
        type the key yields. On this tier the handle is an i32 identifying the
        instance's B3 realm; the read lowers to a host import that resolves
        `key` in THAT instance's realm — the same realm-prefixed provider table
        `spawn` published into (`#<n>/<key>`), yielding that instance's method
        and no other's. Root/sibling hold no handle and share no realm, so they
        cannot name it — supervision-tree addressing (decision 1/2).
        """
        component = get.get("component")
        if not isinstance(component, str) or not component.isidentifier():
            raise EmitError(f"{where}: bad instance-get component {component!r}")
        key = _provision_key(get.get("key"), f"{where}: instance-get key")
        service_name = get.get("service")
        op = _ident(node.get("method"), f"{where}: method")
        # The service type is frozen inline on the node (the typing rule's
        # result), so this tier never re-derives it — it only reads the method's
        # declared ABI off that service.
        service = self.services.get(service_name)
        if service is None:
            raise EmitError(
                f"{where}: instance-get names service {service_name!r}, which is "
                f"not declared")
        spec = (service.get("methods") or {}).get(op)
        if spec is None:
            raise EmitError(
                f"{where}: {key}.{op} is not a method of {service_name} "
                f"(the provision {component}.{key} yields)")
        param_types = [param.get("type") for param in spec.get("params") or []]
        return_type = spec.get("returns")
        args = node.get("args") or []
        if len(args) != len(param_types):
            raise EmitError(
                f"{where}: {key}.{op} takes {len(param_types)} argument(s), "
                f"{len(args)} given")
        # The handle is an i32 instance id; lowering it yields that i32 slot.
        handle = self._lower(get.get("target"), scope, types, where)
        param_wtys: list[str | None] = []
        parts: list[str] = [handle.wat]
        for i, (arg, ptype) in enumerate(zip(args, param_types)):
            # The provision lives in a *different* instance's linear memory, so a
            # rich (pointer) param would cross as a pointer into memory the
            # spawner does not own — the same genuine boundary spawn/config draw.
            # Scalars (Int/Bool/Float) cross by value and resolve cleanly.
            if not _is_scalar_type(ptype):
                raise EmitError(
                    f"{where}: {key}.{op} param {i} is {ptype!r} — only scalar "
                    f"(Int/Bool/Float) values cross the instance-accessor boundary on "
                    f"this tier; a Str/record/List would cross as a pointer into "
                    f"the instance's own memory (use a hosted backend)")
            value = self._lower(arg, scope, types, where)
            wty = _wasm_ty(ptype)
            if _wasm_ty(value.ty) != wty:
                raise EmitError(
                    f"{where}: {key}.{op} param {i} expects {ptype!r} but got a "
                    f"{value.ty!r} value — it crosses this tier's scalar boundary")
            param_wtys.append(wty)
            parts.append(value.wat)
        if not _is_scalar_type(return_type) and not _is_unit_type(return_type):
            raise EmitError(
                f"{where}: {key}.{op} returns {return_type!r} — only scalar "
                f"(Int/Bool/Float) provisions cross the instance-accessor boundary on "
                f"this tier; a rich return is a pointer into the instance's own "
                f"memory (use a hosted backend)")
        result_wty = _wasm_ty(return_type) if not _is_unit_type(return_type) else None
        self.instance_imports[(component, key, op)] = (param_wtys, result_wty)
        # $inst.<Component>.<key>.<op> — bound to the `instance:<Component>`
        # `<key>.<op>` host import; the runtime resolves the handle's realm.
        call = f"(call {_uid('inst', component, key, op)} {' '.join(parts)})".replace("  ", " ")
        return _E(call, return_type)

    def _scalar_operator(self, node: Any, scope: dict[str, str],
                         types: dict[str, str | None], where: str) -> _E:
        if node.get("kind") == "un":
            op = node.get("op")
            operand = self._lower(node.get("operand"), scope, types, where)
            if _is_unit_type(operand.ty):
                raise EmitError(f"{where}: unary `{op}` on a void expression")
            if not _is_scalar_type(operand.ty):
                return self._delegate(node, scope, types, where)
            if op == "-":
                if operand.ty == "Float":
                    return _E(f"(f64.neg {operand.wat})", "Float")
                # `0 - Int.MIN` overflows, so negation traps like any other
                # subtraction rather than being the one wrapping operator.
                return _E(f"(call $int_sub (i64.const 0) {operand.wat})", "Int")
            if op == "!":
                return _E(f"(i32.eqz {operand.wat})", "Bool")
            raise EmitError(f"{where}: unary `{op}` is not lowerable on this tier")

        op = node.get("op")
        left = self._lower(node.get("left"), scope, types, where)
        right = self._lower(node.get("right"), scope, types, where)
        if _is_unit_type(left.ty) or _is_unit_type(right.ty):
            raise EmitError(f"{where}: `{op}` on a void expression")
        operand_ty = left.ty if left.ty == right.ty else None
        instruction = _bin_instr(op, operand_ty) if _is_scalar_type(operand_ty) else None
        if instruction is None:
            # `??`, Str concatenation, Str equality, List `+` — the engine has
            # them and knows the operand types; it refuses with its own reason
            # if the combination is genuinely not lowerable.
            return self._delegate(node, scope, types, where)
        if op in _BOOL_OPS and not _trap_free_operand(
                node.get("right"),
                lambda n: self._lower(n, scope, types, where).ty):
            # item 458: `&&`/`||` short-circuit, and `i32.and`/`i32.or` do not.
            # Same branch the engine's `_bin_expr` emits, in this path's folded
            # spelling, so a guard written in a provide-method body agrees with
            # the identical guard written in a module `fn` — and with the five
            # tiers whose host operator short-circuits for them.
            return _E(
                f"(if (result i32) {left.wat} (then {right.wat}) "
                f"(else (i32.const 0)))" if op == "&&" else
                f"(if (result i32) {left.wat} (then (i32.const 1)) "
                f"(else {right.wat}))", "Bool")
        result_ty = "Bool" if op in _COMPARISON_OPS else "Int"
        return _E(f"({instruction} {left.wat} {right.wat})", result_ty)

    def _statement(self, node: Any, scope: dict[str, str], where: str,
                   types: dict[str, str | None] | None = None) -> str:
        """An expression evaluated for effect: drop an unused result."""
        wat, has_result = self._expr(node, scope, where, types)
        return f"(drop {wat})" if has_result else wat

    # -- delegation to the v3 value engine -----------------------------------

    def _delegate(self, node: Any, scope: dict[str, str],
                  types: dict[str, str | None], where: str) -> _E:
        v3_node = self._to_v3(node, scope, types, where)
        # match/arrow scratch locals have to be declared on the enclosing
        # function, and `_collect_*` stamps ids onto the nodes, so both run
        # before the engine renders the tree.
        binds: set[str] = set()
        scruts: set[str] = set()
        self.v3._collect_match_locals(v3_node, binds, scruts)
        arrows: set[str] = set()
        self.v3._collect_arrow_locals(v3_node, arrows)
        self.extra_locals.update(f"l_{name}" for name in binds)
        self.extra_locals.update(scruts)
        self.extra_locals.update(arrows)
        cdiv_locals: list[str] = []
        self.v3._collect_cdiv_locals(v3_node, cdiv_locals)
        self.extra_locals.update(cdiv_locals)
        self.uses_v3 = True
        self.func_uses_v3 = True
        return self.v3._expr(v3_node, _Scope(dict(scope), dict(types)), where)

    def _open_function(self) -> None:
        """Reset the engine's per-function state before lowering a body.

        `_V3Emitter` keeps arrow/match/loop counters and the scratch-local name
        on itself (they are per-function in the `fn` tier); a component method
        is a function too, so it gets the same fresh state.
        """
        self.v3._tmp = "__revl_tmp"
        self.v3._reset_tmp_pool()
        self.v3._arrows = {}
        self.v3._arrow_counter = 0
        self.v3._flowed_lists = {}
        self.v3._match_counter = 0
        self.v3._cdiv_counter = 0
        self.v3._loop_counter = 0
        # item 379: label ids for loops that carry a `break`/`continue`
        # (docs/design/379-break-continue.md). A SEPARATE counter from
        # `_loop_counter` so it never renumbers `for` scratch temps — a program
        # with no loop control flow keeps byte-identical `$for_*` locals and the
        # anonymous `br 0`/`br 1` skeleton.
        self.v3._brk_labels = 0
        self.v3._loop_label_stack = []
        self.v3._for_temps = []
        self.v3._local_types = {}
        self.extra_locals = set()
        self.func_uses_v3 = False

    # The cordis-wasm runtime documents job id 13 (and any negative id) as its
    # refusal hook for L-Raise tests. Interning would otherwise never produce
    # one, so the name `refuse` is reserved for it: the affordance stays
    # reachable from revl source and is named on both sides instead of being a
    # bare magic number in one of them.
    REFUSING_JOB = "refuse"
    REFUSING_JOB_ID = 13

    def _job_id(self, name: str) -> int:
        """A stable i32 id for a job name.

        Assigned in first-seen order per module, skipping the reserved
        refusal id so an ordinary job can never land on it by accident.
        """
        if name == self.REFUSING_JOB:
            return self.REFUSING_JOB_ID
        if name not in self.job_names:
            nxt = len(self.job_names) + 1
            while nxt == self.REFUSING_JOB_ID or nxt in self.job_names.values():
                nxt += 1
            self.job_names[name] = nxt
        return self.job_names[name]

    def _save_function_state(self) -> tuple:
        """`activate_step` is one function spanning every body segment, but a
        `provide` step in the middle of that body opens functions of its own.
        Save the activation function's rendering state across them."""
        return (self.extra_locals, self.func_uses_v3, self.v3._tmp,
                self.v3._arrows, self.v3._arrow_counter, self.v3._match_counter,
                self.v3._loop_counter, self.v3._for_temps, self.v3._local_types,
                self.v3._brk_labels, self.v3._loop_label_stack)

    def _restore_function_state(self, saved: tuple) -> None:
        (self.extra_locals, self.func_uses_v3, self.v3._tmp,
         self.v3._arrows, self.v3._arrow_counter, self.v3._match_counter,
         self.v3._loop_counter, self.v3._for_temps, self.v3._local_types,
         self.v3._brk_labels, self.v3._loop_label_stack) = saved

    def _to_v3(self, node: Any, scope: dict[str, str],
               types: dict[str, str | None], where: str) -> Any:
        """Rewrite a component-flavoured node into the v3 renderer's vocabulary.

        The two IR dialects differ in exactly three places: names are
        ``name``/``id`` here and ``var``/``name`` there, a call to a top-level
        function is ``fn`` here and ``call`` there, and templates are ``format``
        here and ``interp`` there.  Component-only nodes (`req` calls, `config`,
        `host`) have no v3 spelling, so they are lowered on this path and
        spliced in as an opaque pre-lowered ``__wat`` node.
        """
        if isinstance(node, list):
            return [self._to_v3(item, scope, types, where) for item in node]
        if not isinstance(node, dict):
            return node
        kind = node.get("kind")
        # The frontend's additive `widen` marker (docs/arithmetic.md) sits on
        # the OPERAND, so a rewrite that rebuilds the node must carry it or the
        # v3 engine below sees two widths and refuses a comparison this tier
        # already lowers. `kind: lit/field/index/builtin` fall through the
        # dict-comprehension return, which copies it; these two are rebuilt.
        # The marker rides the SAME dict-display statement, so the statement
        # ledger does not grow a branch no corpus document reaches.
        if kind == "name":
            return {"kind": "var", "name": node.get("id"),
                    **({"widen": node["widen"]} if node.get("widen") else {})}
        if kind == "fn":
            name = _ident(node.get("name"), f"{where}: function")
            if name not in self.fn_by_name and name in self.externs:
                ext = self.externs[name]
                if _extern_wasm_body(ext) is None:
                    available = ", ".join(sorted((ext.get("bodies") or {}))) or "none"
                    raise EmitError(
                        f"{where}: extern `{name}` has no @wasm body — not portable "
                        f"to this backend (available: {available})"
                    )
                # a @wasm-bodied extern lowers to an internal `(func $name …)`
                # emitted into this component's own module, so `call $name`
                # resolves and the component stays self-contained
                if name not in self.needed_externs:
                    self.needed_externs.append(name)
            return {
                "kind": "call",
                "callee": {"kind": "var", "name": name},
                "args": [self._to_v3(arg, scope, types, where)
                         for arg in node.get("args") or []],
                **({"widen": node["widen"]} if node.get("widen") else {}),
            }
        if kind == "format":
            parts: list[list] = []
            args = node.get("args") or []
            for part_kind, part in _format_parts(node.get("template") or ""):
                if part_kind == "text":
                    parts.append(["text", part])
                    continue
                if part >= len(args):
                    raise EmitError(f"{where}: template placeholder ${part} has no argument")
                parts.append(["expr", self._to_v3(args[part], scope, types, where)])
            return {"kind": "interp", "parts": parts}
        callee = node.get("callee")
        if kind == "call" and isinstance(callee, dict) \
                and callee.get("kind") == "field" \
                and isinstance(callee.get("target"), dict) \
                and callee["target"].get("kind") == "instance-get":
            # `s.<key>.method(..)` in the v3 provide-method dialect: a field
            # access (`.method`) on an `instance-get` target, then called. The
            # accessor has no v3 spelling — lower it component-side (resolving
            # `key` in the handle's realm) and splice the pre-lowered call in.
            synth = {"target": callee["target"], "method": callee.get("name"),
                     "args": node.get("args") or []}
            value = self._lower_instance_get_call(synth, callee["target"],
                                                  scope, types, where)
            return {"kind": "__wat", "wat": value.wat, "ty": value.ty}
        if kind in ("config", "host", "req") or (kind == "call" and node.get("callee") is None):
            value = self._lower(node, scope, types, where)
            return {"kind": "__wat", "wat": value.wat, "ty": value.ty}
        return {key: self._to_v3(value, scope, types, where)
                for key, value in node.items()}

    # -- the top-level `fn`s this component needs in its own module ----------

    @staticmethod
    def _called_names(node: Any, acc: set[str]) -> set[str]:
        """Function names referenced anywhere in a tree, in either dialect."""
        if isinstance(node, dict):
            if node.get("kind") == "fn" and isinstance(node.get("name"), str):
                acc.add(node["name"])
            callee = node.get("callee")
            if node.get("kind") == "call" and isinstance(callee, dict) \
                    and callee.get("kind") == "var" and isinstance(callee.get("name"), str):
                acc.add(callee["name"])
            for value in node.values():
                _ComponentEmitter._called_names(value, acc)
        elif isinstance(node, list):
            for value in node:
                _ComponentEmitter._called_names(value, acc)
        return acc

    def _need_fn(self, name: str) -> None:
        if name in self.needed_fns or name not in self.fn_by_name:
            return
        self.needed_fns.append(name)   # before recursing: `fn fib` calls itself
        for inner in sorted(self._called_names(self.fn_by_name[name].get("body"), set())):
            self._need_fn(inner)

    def _witnessed_extern(self, acquire: Any) -> dict | None:
        """The witnessed extern descriptor a step's acquisition calls, or None
        (item 243 Slice 2b). A witnessed effect is spelled as an effect-position
        call to a `witnessed` extern; a component step call renders as an IR
        `fn` node, so matching its name against the witnessed table is how the
        emitter tells a transaction from an ordinary bracket — the exact test
        the python reference tier uses (backends/python/emit.py), so both
        tiers recognise the same programs. Absent/no-match for every other
        acquisition, so non-witnessed effects emit byte-identically to before."""
        if not self.witnessed or not isinstance(acquire, dict):
            return None
        if acquire.get("kind") != "fn":
            return None
        return self.witnessed.get(acquire.get("name"))

    def _register_witnessed_calls(self, expr: Any,
                                  subject: str = "a witnessed extern's `undo`",
                                  ) -> None:
        """Plan every top-level `fn`/@wasm-extern this witnessed extern's
        DECLARED `undo` reaches, exactly as `_to_v3`'s `kind == "fn"` branch
        does for an ordinary body call — the undo lives on the extern
        declaration, not in this component's own body, so `_plan`'s body walk
        never finds it on its own; every witnessed acquisition site calls this
        before anything renders.

        `subject` re-spells the two mentions of `undo` for the caller that
        walks an emission extern's DECLARED `compensate` instead (issue #1979):
        the closure rule is identical, but a bodyless extern it reaches is a
        dropped COMPENSATION, and the refusal has to say so."""
        for name in sorted(self._called_names(expr, set())):
            if name in self.fn_by_name:
                self._need_fn(name)
            elif name in self.externs:
                ext = self.externs[name]
                if _extern_wasm_body(ext) is None:
                    available = ", ".join(sorted((ext.get("bodies") or {}))) or "none"
                    raise EmitError(
                        f"{self.name}: {subject} calls "
                        f"`{name}`, which has no @wasm body — not portable to "
                        f"this backend (available: {available})"
                    )
                if name not in self.needed_externs:
                    self.needed_externs.append(name)

    def _compensated_extern(self, expr: Any) -> dict | None:
        """The emission extern an `emit`'s expression crosses when that extern
        DECLARES its own `compensate` (item 254 / issue #1979), or None. An
        emission call renders as an IR `fn` node, so matching its name against
        the `compensated` table is how this tier tells a compensated crossing
        from an ordinary one — the same test the python and rust reference
        tiers use, so all of them recognise the same programs. Absent/no-match
        for every other emission, so a program with no declared compensation
        emits byte-identically to before."""
        if not self.compensated or not isinstance(expr, dict):
            return None
        if expr.get("kind") != "fn":
            return None
        return self.compensated.get(expr.get("name"))

    def _declared_compensation(self, step: dict) -> Any | None:
        """The compensation one `emit` step registers, as an IR node — or None
        when the crossing compensates nothing (issue #1979, honouring issue
        #1902's ONE-compensation-per-crossing rule): a SITE-SPELLED
        `compensate` clause REPLACES the emitted extern's own declared one, and
        the declared one is the default only when the site spells none. The
        python reference tier states the same precedence, and ts/rust/go
        mirror it — so a program that spells both still gets exactly ONE
        crossing registered, never two.

        Both spellings render through the same component-site renderer, so a
        declared compensation and the equivalent site-spelled one emit the same
        WAT: registering the declared form is a registration, not a new
        mechanism."""
        if step.get("compensate") is not None:
            return step["compensate"]
        ext = self._compensated_extern(step.get("expr"))
        if ext is None:
            return None
        # the declaration's slot is lowered in the pure dialect; `_as_fn_call`
        # re-spells it as the component-site call node the renderer expects
        return _as_fn_call(ext["compensate"])

    def _plan_declared_compensations(self, steps: Any, roots: list[Any]) -> None:
        """Plan every DECLARED compensation reachable from these body steps
        (issue #1979), recursing into the arms of a method-body `if` — the only
        nesting an `emit` can sit in, since the frontend refuses an `emit`
        inside a method `while`/`for` body and an activation body's steps are
        flat.

        A declared compensation lives on the EXTERN's own declaration, not in
        this component's body, so `_plan`'s body walk never finds its call
        closure or its string literals on its own; every `emit` of a compensated
        extern plans it here, before `_collect_string_literals` runs. The
        closure rule is the witnessed `undo`'s — a compensation reaches its own
        top-level `fn`s and @wasm externs, and a bodyless extern it reaches is a
        refusal, never a silently dropped compensation."""
        for step in steps or []:
            if not isinstance(step, dict):
                continue
            if step.get("step") == "emit":
                comp = self._declared_compensation(step)
                if comp is not None:
                    self._register_witnessed_calls(
                        comp,
                        subject="an emission extern's declared `compensate`")
                    # re-planning the same node is harmless: `_need_fn` and
                    # `needed_externs` are set-guarded, and the literal pool is
                    # keyed by value.
                    roots.append(comp)
            self._plan_declared_compensations(
                list(step.get("then") or []) + list(step.get("else") or []),
                roots)
            for method in step.get("methods") or []:
                self._plan_declared_compensations(method.get("body") or [], roots)

    def _plan(self) -> None:
        """Compute the call closure and pool the string literals it can reach.

        Literals must be pooled before anything renders, because `_str_ptr`
        resolves an offset at render time.
        """
        body = self.ir.get("body") or []
        for name in sorted(self._called_names(body, set())):
            self._need_fn(name)
        roots: list[Any] = [body]
        roots.extend(self.fn_by_name[name].get("body") for name in self.needed_fns)
        # item 243 Slice 2b: every witnessed extern this body actually
        # acquires contributes its declared `undo`'s call closure and string
        # literals too — the undo is not reachable from `body` itself (it
        # lives on the extern's own declaration), so it is planned here,
        # before `_collect_string_literals` runs.
        # item 322 Slice 2: the record channel's receiver/method names — read
        # off each witnessed transactional extern's own declaration, never
        # spelled in the body — pooled so `_str_ptr` can name them when a
        # framing call hands them to the host. Empty when record mode is off, so
        # a non-recording component pools exactly what it pooled before.
        record_strings: list[str] = []
        for step in body:
            if step.get("step") in ("let-effect", "effect"):
                wit = self._witnessed_extern(step.get("acquire"))
                if wit is not None and wit.get("undo") is not None:
                    self._register_witnessed_calls(wit["undo"])
                    roots.append(wit["undo"])
                    if self.record:
                        record_strings.append(_ident(wit.get("name"), "record receiver"))
                        record_strings.append(self._wal_undo_name(wit))
                        # ...and, when the author declared the witness position
                        # confidential, the placeholder that stands in for it,
                        # so `_str_ptr` can name it at the framing call below.
                        if wit.get("secret_witness"):
                            record_strings.append(_REDACTED_SECRET)
            elif step.get("step") == "provide":
                # item 324: a witnessed effect inside a PROVIDE-METHOD body
                # (the per-tool-call H1 position) contributes its declared
                # undo's call closure and string literals too — the undo is not
                # reachable from `body` walked above, and the drain renders it
                # in `_module`, so it has to be planned here like the
                # activation-body one.
                for method in step.get("methods") or []:
                    # issue #3339: the effect may sit in an `if` arm
                    for mstep in _method_body_steps(method.get("body")):
                        if mstep.get("step") != "effect":
                            continue
                        wit = self._witnessed_extern(mstep.get("acquire"))
                        if wit is not None and wit.get("undo") is not None:
                            self._register_witnessed_calls(wit["undo"])
                            roots.append(wit["undo"])
        # issue #1979: the same reasoning for an emission extern's DECLARED
        # `compensate` — the slot lives on the declaration, so both the
        # activation-body and the provide-method positions plan it here (the
        # walk above is the witnessed one and covers only `undo`).
        self._plan_declared_compensations(body, roots)
        self.v3._collect_string_literals(roots, extra=record_strings)

    @staticmethod
    def _wal_undo_name(ext: dict) -> str:
        """The declared inverse's call name — the discharge-descriptor's
        `method` (the go tier's `undo_name`, backends/go/emit.py). A witnessed
        extern's `undo` is a top-level call whose callee names the re-issuable
        inverse; recover replays exactly this named call."""
        undo = ext.get("undo") or {}
        callee = undo.get("callee") or {}
        return _ident(callee.get("name") or callee.get("id") or "undo",
                      "record method")

    # -- component -----------------------------------------------------------

    def emit(self) -> str:
        where = self.name
        self._plan()
        self._open_function()
        scope: dict[str, str] = {}
        segments: list[str] = []          # activate_step bodies, in order
        # item 243 Slice 2b (docs/design/teardown-contract.md): one LIFO
        # entry per registered inverse/compensation, tagged with its kind —
        # "bracket" (acquire, replays on commit AND abort), "transactional"
        # (witnessed, abort-only replay + commit discharge, Ok-conditional —
        # over ACTIVATION-REGISTERED entries only; the wasm accumulator is
        # fixed at activation, so there is no method-time half to cover here)
        # or "compensation" (abort-only, Phase 2, best-effort). `_module`
        # reads this single list to build the two-phase `deactivate` — there
        # is no second list, matching the contract's "one LIFO disposer
        # stack" (243 Slice 2a decision 2, carried to this tier).
        entries: list[dict[str, Any]] = []
        provide_funcs: list[str] = []

        for step in self.ir.get("body") or []:
            kind = step.get("step")
            if kind in ("let-effect", "effect") and step.get("subscribe"):
                # item 130: a `subscribe` opens a single-consumer subscription
                # whose `next` awaits a stream item raced against a cancel token —
                # a fiber suspension. This tier awaits only the `Job.run` host op
                # (see the `await` branch below); there is no async host seam for a
                # stream here, so silently erasing the subscription would drop the
                # suspension (and the cancellation-first teardown) semantics.
                # Refuse honestly, matching the awaited-step and `advance` refusals.
                raise EmitError(
                    f"{where}: a stream subscription suspends a fiber; this tier "
                    f"awaits only `Job.run(name)`; streams live on the tiers that "
                    f"lower the subscription protocol ({_STREAM_TIERS}) — try "
                    f"`--backend py`"
                )
            if kind in ("let-effect", "effect", "emit") and step.get("async"):
                # item 131: the awaited effect-composition spellings (`effect
                # await …`, `await emit …`) suspend a fiber. This tier awaits
                # only the `Job.run` host op (see the `await` branch below);
                # there is no async host seam for an acquisition or an emission
                # here, so silently erasing the marker would drop the suspension
                # semantics. Refuse honestly, matching the await-step refusal.
                spelling = "await emit" if kind == "emit" else "effect await"
                verb = "emit" if kind == "emit" else "effect"
                raise EmitError(
                    f"{where}: `{spelling}` suspends a fiber, but this tier "
                    f"awaits only `Job.run(name)` (the runtime's async host op); "
                    f"an awaited {verb} step lives on the hosted backends (py/ts)"
                )
            if kind in ("let-effect", "effect"):
                seg = []
                wit = self._witnessed_extern(step.get("acquire"))
                if wit is not None:
                    index = len(segments) + 1
                    bind = (_ident(step.get("bind"), f"{where}: bind")
                            if kind == "let-effect" else None)
                    wit_lines, entry_wat = self._witnessed_effect_step(
                        index, step["acquire"], wit, scope, where, bind)
                    seg.extend(wit_lines)
                    entries.append({"index": index, "kind": "transactional",
                                    "wat": entry_wat})
                    segments.append("\n      ".join(seg))
                    continue
                if kind == "let-effect":
                    bind = _ident(step.get("bind"), f"{where}: bind")
                    glob = _uid("g", bind)
                    value = self._lower(step["acquire"], scope, {}, where)
                    if _is_unit_type(value.ty):
                        raise EmitError(
                            f"{where}: `let {bind}` binds a void acquisition — "
                            f"use a plain `effect` step"
                        )
                    # the global carries the acquisition's *value*, so an Int
                    # acquisition needs an i64 global, not an i32 one
                    self.globals.append((glob, _wasm_ty(value.ty)))
                    seg.append(f"(global.set {glob} {value.wat})")
                    scope[bind] = f"(global.get {glob})"
                else:
                    seg.append(self._statement(step["acquire"], scope, where))
                index = len(segments) + 1
                entries.append({"index": index, "kind": "bracket",
                                "wat": self._statement(step["undo"], scope, where)})
                segments.append("\n      ".join(seg))
            elif kind == "emit":
                seg = [self._statement(step["expr"], scope, where)]
                index = len(segments) + 1
                # issue #1979: the crossing's compensation is either the
                # SITE-spelled clause (unchanged) or the emitted extern's own
                # DECLARED `compensate` (item 254), which this tier used to
                # drop silently — `restore` appeared in NO entry of the emitted
                # module, and nothing said so. `_declared_compensation` applies
                # issue #1902's precedence (site spelling REPLACES the declared
                # default), so exactly ONE entry registers per crossing, and
                # the declared form renders through the very same renderer as
                # the spelled one.
                comp = self._declared_compensation(step)
                if comp is not None:
                    entries.append({"index": index, "kind": "compensation",
                                    "wat": self._statement(comp, scope, where)})
                segments.append("\n      ".join(seg))
            elif kind == "await":
                # A1 on the substrate: the segment launches an async host op;
                # the runtime awaits the fiber's pending futures before the
                # next boundary check, so the iteration lands (inertia) and a
                # divert during the wait skips every later step
                expr = step.get("expr") or {}
                if expr.get("kind") != "host" or expr.get("fn") != "Job.run" or len(expr.get("args") or []) != 1:
                    raise EmitError(
                        f"{where}: `await` on this tier supports only `Job.run(name)` "
                        f"(the runtime's async host op); other awaitables live on "
                        f"the hosted backends"
                    )
                # `Job.run` takes a name (typecheck.py's host contract), and the
                # runtime's host op takes an i32. A *literal* name is known at
                # compile time, so intern it: each distinct name gets a stable
                # id and the tier keeps the same contract as every other one
                # rather than a private i32 spelling of it. A computed name is
                # not knowable here, and says so.
                arg = expr["args"][0]
                if not (isinstance(arg, dict) and arg.get("kind") == "lit"
                        and isinstance(arg.get("value"), str)):
                    raise EmitError(
                        f"{where}: Job.run needs a literal name on the cordis-wasm "
                        f"tier — the host op is i32-only, so the name is interned "
                        f"at compile time and a computed one cannot be"
                    )
                job_id = self._job_id(arg["value"])
                self.uses_job = True
                segments.append(f"(call $host_job_run (i32.const {job_id}))")
            elif kind == "provide":
                saved = self._save_function_state()
                provide_funcs.extend(self._provide(step, scope, where))
                self._restore_function_state(saved)
            else:
                raise EmitError(f"{where}: unknown step {kind!r}")

        # scratch slots a delegated expression needed inside a body segment or
        # an inverse — they belong to activate_step/deactivate, not a method
        self.activation_locals = sorted(self.extra_locals)
        if self.func_uses_v3:
            self.activation_locals.append(self.v3._tmp)
            # deeper scratch pointers minted by nested allocations in a segment
            self.activation_locals.extend(sorted(self.v3._tmp_extra))
        if self.method_witnessed_externs:
            # item 324: `deactivate_step`'s abort drain holds the popped
            # accumulator cell in this scratch pointer while it replays the
            # inverse (i32, the default `_local_decl` width). Only present when
            # the component actually has a method-body witnessed effect.
            self.activation_locals.append("__mw_dcell")
        if self.method_compensated_externs:
            # issue #1979: the same scratch cell for the METHOD-COMPENSATION
            # accumulator's own drain. Only present when the component actually
            # has a method-body `emit` of a compensated extern.
            self.activation_locals.append("__mc_dcell")
        # item 173: the routed-require selector + dispatch helpers, appended as
        # ordinary internal funcs. Populates `self.globals` (route cursor /
        # served counts), which `_module` renders below — so it must run before
        # it. Empty (no funcs, no globals) for a routes-less program.
        # item 173: a routed provided key is realized by the routing body this
        # component emits for it, so register its exports before the helpers
        # (which populate `self.globals`) are rendered.
        provide_funcs.extend(self._provide_routed(where))
        provide_funcs.extend(self._route_helpers())
        return self._module(segments, entries, provide_funcs)

    def _witnessed_effect_step(self, index: int, acquire: Any, ext: dict,
                               scope: dict[str, str], where: str,
                               bind: str | None) -> tuple[list[str], str]:
        """Emit a witnessed effect (item 243 Slice 2b) for one activation step:
        run the mutation, and on `Ok` register the extern's DECLARED inverse as
        a TRANSACTIONAL entry carrying the `Ok` witness. On `Err` nothing
        registers (Ok-conditional, 243 rule 3/Slice-1 note 1). Returns the
        segment's own lines and the (already Ok-flag-guarded) inverse WAT
        `_module` folds into Phase 1 of the two-phase `deactivate`.

        Unlike a bracket, whose undo is site-spelled and always registers when
        its step ran, a witnessed inverse is the EXTERN'S OWN declared `undo`
        (never a site-spelled one — the accumulator owns it), and registration
        depends on a value only known at runtime (which branch of the Result
        the mutation returned). Two globals per entry carry what a bracket
        needs no extra storage for: `$g_wit_val_<n>` holds the Ok payload (the
        witness) across the activate_step/deactivate call boundary (a wasm
        local does not survive between exported-function calls — only a
        global does, the same reason an ordinary `let` binding uses one), and
        `$g_wit_flag_<n>` records whether Ok was actually returned, since a
        step that ran is not the same as a mutation that registered one.
        """
        _refuse_unscrubbed_secret_referent(ext, where)
        result_value = self._lower(acquire, scope, {}, where)
        if _wasm_ty(result_value.ty) != "i32":
            raise EmitError(
                f"{where}: a witnessed extern's Result is not a linear-memory "
                f"value on this tier — {result_value.ty!r} was not expected"
            )
        witness_ty = ext.get("witness")
        witness_wty = _wasm_ty(witness_ty)
        ok_tag = self.v3._tag_of(result_value.ty, "Ok")

        # a scratch local: it only needs to survive within THIS activate_step
        # call (the tag check + payload extraction happen right here), unlike
        # the witness/flag globals below, which must survive to `deactivate`,
        # a later, separate exported-function call.
        tmp = f"__revl_wit{index}"
        self.extra_locals.add(tmp)

        wit_val_glob = f"$g_wit_val_{index}"
        wit_flag_glob = f"$g_wit_flag_{index}"
        self.globals.append((wit_val_glob, witness_wty))
        self.globals.append((wit_flag_glob, "i32"))

        lines = [f"(local.set ${tmp} {result_value.wat})"]
        # tagged-cell layout: `[u32 tag][pad][slot payload]` (docs/wasm-
        # capabilities.md); the payload sits one `_SLOT` past the cell start.
        payload_addr = f"(i32.add (local.get ${tmp}) (i32.const {_SLOT}))"
        payload_load = self.v3._slot_load(payload_addr, witness_ty)
        # item 322 Slice 2: at REGISTRATION (this Ok branch is exactly the
        # moment the witnessed mutation committed its forward effect and parked
        # its inverse), record mode frames the discharge-descriptor's runtime
        # values out to the host. This is the wasm mirror of the go tier's
        # `revlRecordTransactional` call site (backends/go/emit.py): there the
        # emitted code opens REVL_WAL and fsyncs; here the sandbox has no file,
        # so the module hands (seq, receiver, method, witness) to the
        # `coeffect:revl:wal.record` host import and the driver drains+fsyncs it.
        # The witness crosses as a Str pointer the host reads back through the
        # canonical `[u32 len][bytes]` layout; a non-Str witness is refused in
        # record mode rather than silently narrowed.
        record_call = ""
        if self.record:
            if witness_ty != "Str":
                raise EmitError(
                    f"{where}: the wasm durable-WAL record channel (item 322 "
                    f"Slice 2) marshals a Str witness, but this witnessed extern's "
                    f"witness is {witness_ty!r} — declare a Str-witnessed inverse "
                    f"or emit without --record")
            seq = self._record_seq
            self._record_seq += 1
            self._needs_record_import = True
            receiver_ptr = self.v3._str_ptr(_ident(ext.get("name"), "record receiver"))
            method_ptr = self.v3._str_ptr(self._wal_undo_name(ext))
            # The referent the host drain writes into the durable WAL. Ordinarily
            # the witness itself; when the author declared the witness position
            # confidential (`Result[Secret[W], E]`) the module frames a pointer
            # to the placeholder instead, so the confidential bytes never leave
            # the sandbox at all. The stamp is the compiler's
            # (`secret_witness`), so the decision is made once, here, at the
            # point that frames the record — never at each reader of the log.
            referent = (self.v3._str_ptr(_REDACTED_SECRET)
                        if ext.get("secret_witness")
                        else f"(global.get {wit_val_glob})")
            record_call = (
                f"\n      (call $revl_wal_record (i32.const {seq}) "
                f"{receiver_ptr} {method_ptr} {referent})")
        lines.append(
            f"(if (i32.eq (i32.load (local.get ${tmp})) (i32.const {ok_tag}))\n"
            f"      (then\n"
            f"      (global.set {wit_val_glob} {payload_load})\n"
            f"      (global.set {wit_flag_glob} (i32.const 1))"
            f"{record_call}))"
        )
        if bind is not None:
            glob = _uid("g", bind)
            self.globals.append((glob, "i32"))
            lines.append(f"(global.set {glob} (local.get ${tmp}))")
            scope[bind] = f"(global.get {glob})"

        # The declared `undo` is planned in `_plan` (call closure + string
        # literals); it is a top-level pure expression (docs/design/243-
        # witnessed-externs.md "Slice 1 as implemented" note 1), so its only
        # free name is `result` — the Ok witness this entry captured, never
        # the calling component's own scope. `ext["undo"]` is already in the
        # v3/pure-fn dialect (`_lower_pure_expr` on the frontend), so it is
        # rendered directly through the value engine, bypassing `_to_v3`.
        undo_scope = _Scope({"result": f"(global.get {wit_val_glob})"},
                            {"result": witness_ty})
        undo_value = self.v3._expr(ext["undo"], undo_scope, where)
        undo_wat = (undo_value.wat if _is_unit_type(undo_value.ty)
                   else f"(drop {undo_value.wat})")
        # discharge (commit) drops this reference by simply never reading it
        # again — this tier's teardown accumulator is compiled state, not a
        # host-tracked object graph, so there is nothing further to release;
        # the witness global goes out of scope with the rest of the instance
        # when the fiber is unplugged (witness GC, stated honestly: no
        # separate free is needed or possible on this tier).
        guarded_undo = (
            f"(if (i32.eq (global.get {wit_flag_glob}) (i32.const 1))\n"
            f"      (then\n"
            f"      {undo_wat}))"
        )
        return lines, guarded_undo

    def _method_undo_id(self, ext: dict) -> int:
        """The dispatch index this component assigns the witnessed extern
        `ext`, registering it (first-seen order) as a method-witnessed drain
        participant (item 324). One id per distinct extern, so N tool calls to
        the SAME method share one undo, and two different witnessed methods each
        get their own — the abort drain reads the id off each runtime cell and
        replays that extern's declared inverse."""
        name = ext.get("name")
        for i, seen in enumerate(self.method_witnessed_externs):
            if seen.get("name") == name:
                return i
        self.method_witnessed_externs.append(ext)
        return len(self.method_witnessed_externs) - 1

    def _method_witnessed_step(self, mstep: dict, ext: dict,
                               mscope: dict[str, str], mtypes: dict[str, str | None],
                               mwhere: str) -> str:
        """Emit ONE provide-method witnessed effect (item 324 — the wasm half of
        item 318's H1 gate). Runs the per-call mutation and, on `Ok`, REGISTERS
        the extern's declared inverse (carrying the runtime Ok witness) into the
        component's RUNTIME teardown accumulator `$__mw_head`, so the inverse
        outlives the method call and rides the component activation frame's
        teardown — discharged (skipped) on a clean unload where the mutation is
        the deliverable, replayed on abort. On `Err` nothing registers
        (Ok-conditional, 243 rule 3), exactly like the activation-body path.

        The disposal-ordering discipline (the soundness hazard item 318 found on
        py, checked here for wasm): the entry is NEVER drained at method return
        — a per-call disposal would observe `$__committed == 0` while the
        session is still live and WRONGLY revert the deliverable. It is parked
        in the linked list and drained ONLY by `deactivate`/`deactivate_step`,
        gated on `$__committed`, where the commit-vs-abort bit is already
        settled — the wasm analogue of py's park-for-drain. Consistent with the
        teardown contract's `activation-registered-only` wasm preemption row:
        `$__mw_head` is a component-instance global torn down with the instance,
        drained by the component's own teardown, never by a per-call epoch."""
        result_value = self._lower(mstep["acquire"], mscope, mtypes, mwhere)
        if _wasm_ty(result_value.ty) != "i32":
            raise EmitError(
                f"{mwhere}: a witnessed extern's Result is not a linear-memory "
                f"value on this tier — {result_value.ty!r} was not expected"
            )
        witness_ty = ext.get("witness")
        ok_tag = self.v3._tag_of(result_value.ty, "Ok")
        undo_id = self._method_undo_id(ext)
        # the undo's own call closure + string literals were planned in `_plan`
        # (which now walks provide-method bodies too); nothing to plan here.

        # two method-scoped scratch pointers: the Result cell and the freshly
        # allocated accumulator cell. Both i32 (default `_local_decl` width).
        self.extra_locals.add("__revl_mw_res")
        self.extra_locals.add("__revl_mw_cell")
        self.func_uses_v3 = True  # this body reaches linear memory ($alloc)

        payload_addr = f"(i32.add (local.get $__revl_mw_res) (i32.const {_SLOT}))"
        payload_load = self.v3._slot_load(payload_addr, witness_ty)
        witness_store = self.v3._slot_store("(local.get $__revl_mw_cell)",
                                            payload_load, witness_ty)
        # cell layout, three 8-byte slots (`$alloc(24)` keeps it 8-aligned):
        #   +0  witness (the Ok payload, in the uniform 8-byte slot form)
        #   +8  undo_id (i64) — which declared inverse the drain dispatches to
        #   +16 next    (i32) — the previous head, so the list is newest-first
        return (
            f"(local.set $__revl_mw_res {result_value.wat})\n    "
            f"(if (i32.eq (i32.load (local.get $__revl_mw_res)) (i32.const {ok_tag}))\n"
            f"      (then\n"
            f"      (local.set $__revl_mw_cell (call $alloc (i32.const 24)))\n"
            f"      {witness_store}\n"
            f"      (i64.store (i32.add (local.get $__revl_mw_cell) (i32.const 8))"
            f" (i64.const {undo_id}))\n"
            f"      (i32.store (i32.add (local.get $__revl_mw_cell) (i32.const 16))"
            f" (global.get $__mw_head))\n"
            f"      (global.set $__mw_head (local.get $__revl_mw_cell))\n"
            f"      (global.set $__mw_count"
            f" (i32.add (global.get $__mw_count) (i32.const 1)))))"
        )

    def _method_drain(self, where: str) -> list[str]:
        """The abort-only Phase-1 drain of the runtime method-witnessed
        accumulator (item 324), one cell per `deactivate_step` call — the same
        one-entry-per-call idiom the static chain uses, so a host can bound each
        replay individually. Pops the newest cell, replays the declared inverse
        for the extern its `undo_id` names (against the exact Ok witness the cell
        captured), decrements the live count, and reports more-work; only once
        `$__mw_head` empties does control fall through to the static abort chain.
        These cells are the NEWEST inverses (registered after activation, per
        tool call), so draining them first is the component-level LIFO the
        contract asks for — method inverses ahead of activation-body ones.

        Never reached on a clean unload: the whole block is emitted inside the
        `$__committed == 0` branch, so a commit discharges every method entry by
        simply never walking the list (witness GC on this tier — the cells go
        out of scope with the instance)."""
        # Guard on the live COUNT, not on `$__mw_head != 0`: the bump heap can
        # legitimately hand out address 0 as a cell (a literal-free module's
        # heap starts at 0), so 0 is a valid list node, not a reliable empty
        # sentinel. The count is the exact number of parked inverses, so it
        # drives the "one more to drain" decision unambiguously.
        out: list[str] = [
            "      (if (global.get $__mw_count)",
            "        (then",
            "        (local.set $__mw_dcell (global.get $__mw_head))",
            "        (global.set $__mw_head"
            " (i32.load (i32.add (local.get $__mw_dcell) (i32.const 16))))",
            "        (global.set $__mw_count"
            " (i32.sub (global.get $__mw_count) (i32.const 1)))",
        ]
        for undo_id, ext in enumerate(self.method_witnessed_externs):
            witness_ty = ext.get("witness")
            witness_load = self.v3._slot_load("(local.get $__mw_dcell)", witness_ty)
            undo_scope = _Scope({"result": witness_load}, {"result": witness_ty})
            undo_value = self.v3._expr(ext["undo"], undo_scope, where)
            undo_wat = (undo_value.wat if _is_unit_type(undo_value.ty)
                        else f"(drop {undo_value.wat})")
            out.append(
                f"        (if (i64.eq (i64.load"
                f" (i32.add (local.get $__mw_dcell) (i32.const 8)))"
                f" (i64.const {undo_id}))\n"
                f"          (then\n"
                f"          {undo_wat}))")
        out.append("        (return (i32.const 1))))")
        return out

    def _method_comp_id(self, ext: dict) -> int:
        """The dispatch index this component assigns the compensated extern
        `ext`, registering it (first-seen order) as a method-compensation drain
        participant (issue #1979). One id per distinct extern, so N tool calls
        to the SAME compensated method share one compensation, and two
        different ones each get their own — the abort drain reads the id off
        each runtime cell and replays that extern's declared compensation. The
        exact compensation twin of `_method_undo_id` above."""
        name = ext.get("name")
        for i, seen in enumerate(self.method_compensated_externs):
            if seen.get("name") == name:
                return i
        self.method_compensated_externs.append(ext)
        # The v3-dialect form of the extern's DECLARED compensation, converted
        # ONCE here — while this component's function state is still being
        # built — so the abort drain can render it with the same value engine
        # the SITE-spelled compensation goes through (`_to_v3` is exactly what
        # `_lower`'s `fn` branch calls, so the two spellings render
        # identically). Converting here rather than at drain time also means
        # the extern/fn this compensation calls is registered as needed before
        # `_module` builds the module's function list.
        self.method_comp_nodes[name] = self._to_v3(
            _as_fn_call(ext["compensate"]), {}, {},
            f"{self.name}: declared compensation of emission extern `{name}`")
        return len(self.method_compensated_externs) - 1

    def _method_compensation_step(self, ext: dict, where: str) -> str:
        """Register ONE provide-method compensation into the component's RUNTIME
        teardown accumulator `$__mc_head` (issue #1979 — the wasm half of item
        254's emission slot, and the compensation twin of item 324's
        `_method_witnessed_step` above).

        The emission itself is one-way: it CROSSED the moment the host body ran,
        and an emission carries no Result, so there is no Ok-conditional here —
        the activation-body path registers its compensation unconditionally too.
        What is parked is therefore not a captured value but the IDENTITY of the
        declared compensation to replay: a `comp_id` index into
        `self.method_compensated_externs`, plus the list link. Nothing else needs
        capturing, because a declared `compensate` runs with no variables in
        scope (the frontend refuses one that names any), so its wat is the same
        at drain time as it would have been at crossing time.

        Disposal ordering (the soundness hazard item 318 found on py, restated
        for item 324 and again here): the entry is NEVER drained at method
        return — a per-call disposal would observe `$__committed == 0` while the
        session is still live and WRONGLY replay the compensation. It is parked
        in the linked list and drained ONLY by `deactivate`/`deactivate_step`,
        gated on `$__committed`, where the commit-vs-abort bit is settled."""
        comp_id = self._method_comp_id(ext)
        # one method-scoped scratch pointer for the freshly allocated cell
        # (i32, the default `_local_decl` width). The compensation's own call
        # closure + string literals were planned in `_plan`, which walks
        # provide-method bodies for exactly this reason.
        self.extra_locals.add("__revl_mc_cell")
        self.func_uses_v3 = True  # this body reaches linear memory ($alloc)
        # cell layout, two 8-byte slots (`$alloc(16)` keeps it 8-aligned):
        #   +0  comp_id (i64) — which declared compensation the drain replays
        #   +8  next    (i32) — the previous head, so the list is newest-first
        return (
            f"(local.set $__revl_mc_cell (call $alloc (i32.const 16)))\n    "
            f"(i64.store (local.get $__revl_mc_cell) (i64.const {comp_id}))\n    "
            f"(i32.store (i32.add (local.get $__revl_mc_cell) (i32.const 8))"
            f" (global.get $__mc_head))\n    "
            f"(global.set $__mc_head (local.get $__revl_mc_cell))\n    "
            f"(global.set $__mc_count"
            f" (i32.add (global.get $__mc_count) (i32.const 1)))"
        )

    def _method_comp_drain(self, where: str) -> list[str]:
        """The abort-only drain of the runtime method-compensation accumulator
        (issue #1979), one cell per `deactivate_step` call — the same
        one-entry-per-call idiom the static chain and item 324's drain use, so a
        host can bound each replay individually. Pops the newest cell, replays
        the DECLARED compensation of the extern its `comp_id` names, decrements
        the live count, and reports more-work; only once the list empties does
        control fall through to item 324's witnessed drain and then the static
        abort chain.

        These cells are the newest compensations of all (registered per tool
        call, after activation), and a compensation is a Phase-2 entry, so
        draining them ahead of everything else is the component-level LIFO the
        contract asks for: method compensations, then method inverses, then the
        activation-body chain.

        Never reached on a clean unload: the whole block is emitted inside the
        `$__committed == 0` branch, so a commit discharges every method entry by
        simply never walking the list (the cells go out of scope with the
        instance when the fiber is unplugged)."""
        # Guard on the live COUNT, not on `$__mc_head != 0`: the bump heap can
        # legitimately hand out address 0 as a cell, so 0 is a valid list node,
        # not a reliable empty sentinel (the same reason item 324's drain counts).
        out: list[str] = [
            "      (if (global.get $__mc_count)",
            "        (then",
            "        (local.set $__mc_dcell (global.get $__mc_head))",
            "        (global.set $__mc_head"
            " (i32.load (i32.add (local.get $__mc_dcell) (i32.const 8))))",
            "        (global.set $__mc_count"
            " (i32.sub (global.get $__mc_count) (i32.const 1)))",
        ]
        for comp_id, ext in enumerate(self.method_compensated_externs):
            comp_node = self.method_comp_nodes[ext["name"]]
            comp_value = self.v3._expr(comp_node, _Scope({}, {}), where)
            comp_wat = (comp_value.wat if _is_unit_type(comp_value.ty)
                        else f"(drop {comp_value.wat})")
            out.append(
                f"        (if (i64.eq (i64.load (local.get $__mc_dcell))"
                f" (i64.const {comp_id}))\n"
                f"          (then\n"
                f"          {comp_wat}))")
        out.append("        (return (i32.const 1))))")
        return out

    def _provide(self, step: dict, scope: dict[str, str], where: str) -> list[str]:
        # a provision key may be namespaced (`acme::greeter`); the qualified
        # string is the wiring identity and the WAT address, so it is carried
        # through verbatim (`_provision_key`, above).
        key = _provision_key(step.get("name"), f"{where}: provide key")
        service_name = step.get("service")
        service = self.services.get(service_name)
        if service is None or self.provides.get(key) != service_name:
            raise EmitError(f"{where}: provide {key!r} does not match the component header")
        declared = service.get("methods") or {}
        funcs = []
        for method in step.get("methods") or []:
            mname = _ident(method.get("name"), f"{where}: method")
            spec = declared.get(mname)
            if spec is None:
                raise EmitError(f"{where}: {mname!r} is not a method of {service_name}")
            spec_params = spec.get("params") or []
            params = [_ident(p, f"{where}: param") for p in method.get("params") or []]
            if len(params) != len(spec_params):
                raise EmitError(f"{where}: method {mname!r} arity does not match the service")

            self._open_function()
            # the allocation scratch slot must not shadow a binding of the
            # method's own (the `fn` tier picks its temp the same way)
            self.v3._tmp = self.v3._fresh_tmp(
                set(params) | {mstep.get("name") for mstep in method.get("body") or []
                               if isinstance(mstep.get("name"), str)})
            mscope = dict(scope)
            mtypes: dict[str, str | None] = {name: "Int" for name in scope}
            decl = []
            for i, param in enumerate(params):
                # each service parameter crosses at the width of its declared
                # type: an `Int` is a 64-bit *value*, a Str/List/record/variant/
                # Opt/Result is an i32 *pointer* into this module's memory.
                ptype = spec_params[i].get("type")
                pwty = self._boundary_wty(ptype, f"{where}: {key}.{mname} param {param!r}")
                decl.append(f"(param $p_{param} {pwty})")
                mscope[param] = f"(local.get $p_{param})"
                mtypes[param] = ptype
            result_wty = self._boundary_wty(spec.get("returns"),
                                            f"{where}: {key}.{mname} return")
            has_result = result_wty is not None
            if has_result:
                decl.append(f"(result {result_wty})")

            body_lines = []
            mlocals: list[str] = []
            mwhere = f"{where}.{key}.{mname}"
            # issue #548 / item 458: control flow in a provide-method body.
            # `break`/`continue` need named wasm labels (there is no native
            # break), so a per-method loop-label stack mirrors the fn renderer's
            # `_loop_label_stack`. Each entry is `(kind, break_target,
            # continue_target)`: a `while`'s `continue` re-tests at the loop
            # head, a `for`'s at the inner `$cnt` block so the cursor increment
            # after the body still runs. `for (x of xs)` walks the same
            # in-memory list layout the fn `_emit_for` walks, re-spelled here
            # against the method path's own `$name` locals and `self._lower`
            # value engine so it agrees with the rest of the body by
            # construction (item 458 closed the tracked wasm `for` remainder).
            mloop_labels: list[tuple[str, str, str]] = []

            def emit_mstep(mstep: dict, out_lines: list[str],
                           top_level: bool = False) -> None:
                mkind = mstep.get("step")
                if mkind == "return":
                    # A trailing top-level return leaves its value on the stack
                    # and the function returns by falling off the end — the
                    # original, byte-stable rendering. A return NESTED in
                    # control flow (issue #548) must branch out explicitly, and
                    # a value it produced would otherwise be left on the stack of
                    # an operand-less `(if)`/`(loop)`, so it emits `(return)`.
                    ret = "" if top_level else " (return)"
                    if mstep.get("expr") is None:
                        # a void service operation: `{"step": "return",
                        # "expr": null}` is the natural body, and wasm has the
                        # instruction for it
                        if has_result:
                            raise EmitError(
                                f"{mwhere}: bare `return` in a method the service "
                                f"declares as returning {spec.get('returns')!r}"
                            )
                        out_lines.append("(return)")
                        return
                    value = self._lower(mstep["expr"], mscope, mtypes, mwhere)
                    if has_result and _is_unit_type(value.ty):
                        raise EmitError(f"{mwhere}: void expression returned from a typed method")
                    # ABI-width agreement: a rich value crosses as a pointer when
                    # the operation is declared over that rich type, but a value
                    # whose wasm width disagrees with the declared return (a List
                    # from an Int-declared op) is a real mismatch and stays refused.
                    if has_result and _wasm_ty(value.ty) != result_wty:
                        raise EmitError(
                            f"{mwhere}: a {value.ty!r} value cannot cross this tier's "
                            f"scalar service boundary — the operation is declared "
                            f"{spec.get('returns')!r}; compound values stay inside the "
                            f"module (return them from a `fn`, or use a hosted backend)"
                        )
                    out_lines.append(
                        f"{value.wat}{ret}" if has_result
                        else f"(drop {value.wat}){ret}" if not _is_unit_type(value.ty)
                        else f"{value.wat}{ret}")
                elif mkind == "emit":
                    out_lines.append(self._statement(mstep["expr"], mscope, mwhere, mtypes))
                    if mstep.get("compensate") is not None:
                        # issue #1979: a compensation SPELLED at this site is
                        # still refused — it is an arbitrary expression that may
                        # name method locals (which a runtime cell would have to
                        # capture), whereas the RUNTIME accumulator below parks
                        # the IDENTITY of an extern's DECLARED compensation,
                        # which by construction runs with no variables in scope.
                        # The refusal names the tier limit and the one spelling
                        # that IS registered here, so nothing is dropped
                        # silently — which is the whole point of this fix.
                        raise EmitError(
                            f"{mwhere}: method-time compensation is not lowerable — "
                            f"the wasm accumulator is the activation state machine "
                            f"(plus the runtime method-compensation accumulator, "
                            f"which registers only an extern's DECLARED "
                            f"`compensate`); declare `compensate` on the extern "
                            f"itself (#1979) or use a hosted backend for "
                            f"method-time compensation"
                        )
                    ext = self._compensated_extern(mstep.get("expr"))
                    if ext is not None:
                        # the extern DECLARES a compensation and this site
                        # spells none, so the declared default applies — parked
                        # in the runtime accumulator, which `deactivate_step`
                        # drains on abort (issue #1979).
                        out_lines.append(self._method_compensation_step(ext, mwhere))
                elif mkind in ("let", "assign"):
                    # a plain value binding: a wasm local, since a method body
                    # is a function and locals are exactly what it has
                    name = mstep.get("name")
                    if not isinstance(name, str) or not name.isidentifier():
                        raise EmitError(f"{mwhere}: bad binding name {name!r}")
                    value = self._lower(mstep["value"], mscope, mtypes, mwhere)
                    if _is_unit_type(value.ty):
                        raise EmitError(f"{mwhere}: `{name}` is bound to a void expression")
                    if mkind == "let":
                        if name in mlocals:
                            raise EmitError(f"{mwhere}: `{name}` is already bound")
                        mlocals.append(name)
                        mscope[name] = f"(local.get $l_{name})"
                        mtypes[name] = value.ty
                        self.v3._declare_local(f"l_{name}", value.ty, mwhere)
                    elif name not in mlocals:
                        raise EmitError(f"{mwhere}: `{name}` is not declared")
                    out_lines.append(f"(local.set $l_{name} {value.wat})")
                elif mkind == "if":
                    # issue #548: control flow over the method's value
                    # computation. The arms are pure method steps, so they
                    # recurse through `emit_mstep` — the same `(if (then) (else))`
                    # skeleton the fn renderer's `_emit_stmts` emits.
                    cond = self._lower(mstep["cond"], mscope, mtypes, mwhere)
                    then_lines: list[str] = []
                    for s in mstep.get("then") or []:
                        emit_mstep(s, then_lines)
                    else_lines: list[str] = []
                    for s in mstep.get("else") or []:
                        emit_mstep(s, else_lines)
                    out_lines.append(cond.wat)
                    out_lines.append("(if")
                    out_lines.append("  (then")
                    out_lines.extend("    " + line for line in then_lines)
                    out_lines.append("  )")
                    if mstep.get("else"):
                        out_lines.append("  (else")
                        out_lines.extend("    " + line for line in else_lines)
                        out_lines.append("  )")
                    out_lines.append(")")
                elif mkind == "while":
                    cond = self._lower(mstep["cond"], mscope, mtypes, mwhere)
                    body = mstep.get("body") or []
                    if self.v3._loop_control_targets(
                            body, frozenset({"break", "continue"})):
                        self.v3._brk_labels += 1
                        n2 = self.v3._brk_labels
                        brk, top = f"$revl_mbrk_{n2}", f"$revl_mtop_{n2}"
                        mloop_labels.append(("while", brk, top))
                        body_lines2: list[str] = []
                        for s in body:
                            emit_mstep(s, body_lines2)
                        mloop_labels.pop()
                        out_lines.append(f"(block {brk}")
                        out_lines.append(f"  (loop {top}")
                        out_lines.append("    " + cond.wat)
                        out_lines.append("    (i32.eqz)")
                        out_lines.append(f"    (br_if {brk})")
                        out_lines.extend("    " + line for line in body_lines2)
                        out_lines.append(f"    (br {top})")
                        out_lines.append("  )")
                        out_lines.append(")")
                    else:
                        body_lines2 = []
                        for s in body:
                            emit_mstep(s, body_lines2)
                        out_lines.append("(block")
                        out_lines.append("  (loop")
                        out_lines.append("    " + cond.wat)
                        out_lines.append("    (i32.eqz)")
                        out_lines.append("    (br_if 1)")
                        out_lines.extend("    " + line for line in body_lines2)
                        out_lines.append("    (br 0)")
                        out_lines.append("  )")
                        out_lines.append(")")
                elif mkind == "break":
                    if not mloop_labels:
                        raise EmitError(f"{mwhere}: `break` outside a loop")
                    out_lines.append(f"(br {mloop_labels[-1][1]})")
                elif mkind == "continue":
                    if not mloop_labels:
                        raise EmitError(f"{mwhere}: `continue` outside a loop")
                    out_lines.append(f"(br {mloop_labels[-1][2]})")
                elif mkind == "for":
                    # `for (x of xs)` over a List `[u32 count][pad][slot0]…` in
                    # linear memory — the fn `_emit_for` cursor walk, re-spelled
                    # against the method path. The cursor locals ($for_ptr /
                    # $for_cnt / $for_idx) stay i32 (an address and two counters,
                    # none an observable `Int`); the bind is an ordinary method
                    # local of the element type. The arms are pure (a registering
                    # step inside a method control-flow body is refused at
                    # lowering), so the walk carries no teardown.
                    iter_val = self._lower(mstep["iterable"], mscope, mtypes, mwhere)
                    if not _is_list_type(iter_val.ty):
                        raise EmitError(
                            f"{mwhere}: `for … of` iterates a List, got {iter_val.ty!r}")
                    elem_ty = _list_elem(iter_val.ty)
                    bind = mstep.get("bind")
                    if not isinstance(bind, str) or not bind.isidentifier():
                        raise EmitError(f"{mwhere}: bad loop bind {bind!r}")
                    # per-method cursor id (reset with the engine's loop counter
                    # in `_open_function`); `for_*` mirrors the fn tier's names,
                    # and a method is its own function so nothing clashes.
                    self.v3._loop_counter += 1
                    fid = self.v3._loop_counter
                    ptr, cnt, idx = (f"$for_ptr_{fid}", f"$for_cnt_{fid}",
                                     f"$for_idx_{fid}")
                    for scratch in (f"for_ptr_{fid}", f"for_cnt_{fid}",
                                    f"for_idx_{fid}"):
                        self.extra_locals.add(scratch)  # i32 by default decl
                    if bind in mlocals:
                        raise EmitError(f"{mwhere}: `{bind}` is already bound")
                    mlocals.append(bind)
                    mscope[bind] = f"(local.get $l_{bind})"
                    mtypes[bind] = elem_ty
                    self.v3._declare_local(f"l_{bind}", elem_ty, mwhere)
                    element = self.v3._slot_load(
                        f"(i32.add (local.get {ptr}) "
                        f"(i32.add (i32.const {_SLOT}) "
                        f"(i32.mul (local.get {idx}) (i32.const {_SLOT}))))",
                        elem_ty)
                    prologue = [
                        iter_val.wat, f"(local.set {ptr})",
                        f"(i32.load (local.get {ptr}))", f"(local.set {cnt})",
                        "(i32.const 0)", f"(local.set {idx})",
                    ]
                    body = mstep.get("body") or []
                    if self.v3._loop_control_targets(
                            body, frozenset({"break", "continue"})):
                        # named labels: `continue` -> the inner `$cnt` block so
                        # the `idx += 1` after the body still runs; `break` ->
                        # `$brk`.
                        self.v3._brk_labels += 1
                        ln = self.v3._brk_labels
                        brk, top, cntl = (f"$revl_mbrk_{ln}", f"$revl_mtop_{ln}",
                                          f"$revl_mcnt_{ln}")
                        mloop_labels.append(("for", brk, cntl))
                        body_lines2 = []
                        for s in body:
                            emit_mstep(s, body_lines2)
                        mloop_labels.pop()
                        out_lines.extend(prologue)
                        out_lines.append(f"(block {brk}")
                        out_lines.append(f"  (loop {top}")
                        out_lines.append(
                            f"    (i32.ge_s (local.get {idx}) (local.get {cnt}))")
                        out_lines.append(f"    (br_if {brk})")
                        out_lines.append(f"    {element}")
                        out_lines.append(f"    (local.set $l_{bind})")
                        out_lines.append(f"    (block {cntl}")
                        out_lines.extend("      " + line for line in body_lines2)
                        out_lines.append("    )")
                        out_lines.append(
                            f"    (local.set {idx} "
                            f"(i32.add (local.get {idx}) (i32.const 1)))")
                        out_lines.append(f"    (br {top})")
                        out_lines.append("  )")
                        out_lines.append(")")
                    else:
                        body_lines2 = []
                        for s in body:
                            emit_mstep(s, body_lines2)
                        out_lines.extend(prologue)
                        out_lines.append("(block")
                        out_lines.append("  (loop")
                        out_lines.append(
                            f"    (i32.ge_s (local.get {idx}) (local.get {cnt}))")
                        out_lines.append("    (br_if 1)")
                        out_lines.append(f"    {element}")
                        out_lines.append(f"    (local.set $l_{bind})")
                        out_lines.extend("    " + line for line in body_lines2)
                        out_lines.append(
                            f"    (local.set {idx} "
                            f"(i32.add (local.get {idx}) (i32.const 1)))")
                        out_lines.append("    (br 0)")
                        out_lines.append("  )")
                        out_lines.append(")")
                elif mkind == "effect" and self._witnessed_extern(mstep.get("acquire")) is not None:
                    # item 324: a WITNESSED effect in a provide-method body is
                    # the per-tool-call H1 gate — valid, and registers its
                    # inverse into the component's runtime teardown accumulator
                    # (`_method_witnessed_step`). A plain (non-witnessed) effect,
                    # a `let-effect` (spawn/acquire), and method-time compensation
                    # all stay refused below: this tier admits only the witnessed
                    # position item 318 opened, nothing more.
                    ext = self._witnessed_extern(mstep["acquire"])
                    out_lines.append(
                        self._method_witnessed_step(mstep, ext, mscope, mtypes, mwhere))
                elif mkind in ("effect", "let-effect"):
                    raise EmitError(
                        f"{mwhere}: method-time effects are not lowerable — the "
                        f"wasm accumulator is fixed at activation (state machine); "
                        f"use a hosted backend for dynamic method-time acquisition"
                    )
                else:
                    raise EmitError(f"{mwhere}: unknown step {mkind!r}")

            for mstep in method.get("body") or []:
                emit_mstep(mstep, body_lines, top_level=True)

            header = f'(func (export "{_wat_string(self._provide_prefix(key) + "." + mname)}") {" ".join(decl)}'.rstrip()
            # wasm requires local declarations before the body — and each one
            # now has to be declared at the width of the value it holds, which
            # is only known once the body has been lowered (`_declare_local`)
            # A user binding is the local `$l_<name>`, the same spelling a v3
            # function gives it, so no binding can take the name of a
            # parameter (`$p_<name>`) or of an emitter scratch slot
            # (`$for_ptr_<n>`, `$__revl_wit<n>`, ...), none of which starts
            # with `l_` (issue #1756). A match bind already lands on `l_<name>`,
            # so one declared both ways is declared once.
            user_locals = [f"l_{name}" for name in mlocals]
            header += "".join(self.v3._local_decl(name) for name in user_locals)
            # scratch slots the value engine needs (match binds + scrutinee
            # pointers, inlined-arrow params, the allocation temporary)
            for extra in sorted(self.extra_locals - set(user_locals)):
                header += self.v3._local_decl(extra)
            if self.func_uses_v3:
                header += f" (local ${self.v3._tmp} i32)"
                # deeper scratch pointers from nested allocations in the body
                for extra in sorted(self.v3._tmp_extra):
                    header += f" (local ${extra} i32)"
            body = "\n    ".join(body_lines) if body_lines else "nop"
            funcs.append(f"  {header}\n    {body})")
        missing = set(declared) - {m.get("name") for m in step.get("methods") or []}
        if missing:
            raise EmitError(f"{where}: provision {key!r} is missing method {sorted(missing)[0]!r}")
        return funcs

    def _module(self, segments: list[str], entries: list[dict[str, Any]], provide_funcs: list[str]) -> str:
        # the activation function's local widths come from the engine's
        # per-function record, and `_emit_function` below resets it — so render
        # the declarations before the `fn`s are emitted, not after
        activation_decls = "".join(self.v3._local_decl(name)
                                   for name in self.activation_locals)
        # the top-level `fn`s this component calls are emitted into its own
        # module, so `call $name` resolves and the component stays a single
        # self-contained artifact for the runtime to instantiate
        # A `fn` in a component module is reached by `(call $fn.<name>)` from
        # the provide methods; nothing calls it by export, and an export would
        # share a namespace with the module's own (`deactivate`, `memory`,
        # `abort`, ...), so a `fn deactivate` broke the module (issue #1756).
        fn_defs = [self.v3._emit_function(self.fn_by_name[name], export=False)
                   for name in self.needed_fns]
        # @wasm-bodied externs this component calls, emitted as internal funcs
        extern_defs = [_emit_extern_func(self.externs[name], self.v3._check_type)
                       for name in self.needed_externs]
        fn_defs = extern_defs + fn_defs
        rendered = "\n".join(provide_funcs + fn_defs + segments
                             + [entry["wat"] for entry in entries])
        # linear memory is pulled in only when something actually reaches for
        # it, so a scalar-only component emits no memory at all
        needs_memory = (self.boundary_uses_memory
                        or (self.uses_v3 and any(token in rendered for token in _MEMORY_TOKENS))
                        # item 324: the runtime accumulator allocates a cell per
                        # per-tool-call witnessed mutation, so it always needs
                        # linear memory even if nothing else in the module does.
                        or bool(self.method_witnessed_externs)
                        # issue #1979: the same for the method-compensation
                        # accumulator (a cell per compensated tool call).
                        or bool(self.method_compensated_externs)
                        # item 322 Slice 2: the record channel passes the
                        # receiver/method names as pointers into the pooled data,
                        # so the module needs a memory to export even if its own
                        # body reaches for none. Gated on an actual framing call.
                        or self._needs_record_import)
        # the checked-arithmetic and named-division helpers are *not* memory:
        # `x + 1` traps on overflow through `$int_add` in a component that
        # never touches linear memory, so they get their own gate. (Before
        # this, `x.div_floor(2)` in a memory-free component emitted a call to
        # an `$int_div_floor` that was never defined.)
        needs_arith = any(token in rendered for token in _ARITH_TOKENS)

        # the two `deactivate_step` dispatch chains (docs/design/teardown-
        # contract.md): computed here, once, so both the `revl:teardown`
        # custom section (which needs each entry's DISPATCH position, not
        # just its registration seq) and the two-phase `deactivate_step` body
        # further down read the exact same K-ordering.
        #
        # Committed: only `bracket` entries replay (LIFO) — release still
        # happens on a clean unload. `transactional`/`compensation` entries
        # DISCHARGE: they are simply absent from this chain, so a clean
        # commit never even reaches for their inverse (witness GC — there is
        # nothing further to free on this tier; the witness globals go out of
        # scope with the rest of the instance when the fiber is unplugged).
        #
        # Aborted: Phase 1 is `bracket` + `transactional` entries LIFO, in
        # their ORIGINAL INTERLEAVED registration order (never grouped by
        # kind — the contract's "LIFO over the whole stack"); Phase 2 is
        # `compensation` entries LIFO, strictly after every Phase-1 entry.
        # `transactional`'s own wat is already guarded by its Ok-registration
        # flag (`_witnessed_effect_step`), so an entry whose mutation actually
        # returned `Err` is a correctly-skipped no-op here, not a residue.
        commit_chain = [entry for entry in reversed(entries) if entry["kind"] == "bracket"]
        phase1 = [entry for entry in reversed(entries) if entry["kind"] in ("bracket", "transactional")]
        phase2 = [entry for entry in reversed(entries) if entry["kind"] == "compensation"]
        abort_chain = phase1 + phase2
        # Additive gate (item 243 Slice 2b): a program with no `witnessed`
        # extern and no `emit ... compensate ...` step has nothing for the
        # commit/abort split to distinguish — every entry is a `bracket`, and
        # a bracket replays on commit AND abort alike, so `commit_chain` and
        # `abort_chain`'s Phase-1 half are the same LIFO list either way. The
        # new scaffold ($__committed/$__dstep globals, `committed()`,
        # `deactivate_step()`) is therefore emitted ONLY when this component
        # actually registers a `transactional`/`compensation` entry; every
        # other component's `deactivate` renders EXACTLY as it did before
        # this slice (the single flat LIFO pass), matching the additive
        # discipline the go/rust Slice-2b landings already established
        # (go's `_COMP_NEEDS_TEARDOWN`, rust's `_body_has_witnessed`/
        # `_body_has_compensate`) — a program that never uses the feature
        # never sees a byte of it in its emitted output.
        needs_teardown_scaffold = any(
            entry["kind"] in ("transactional", "compensation") for entry in entries)
        # item 324: a component whose provide methods register per-tool-call
        # witnessed inverses needs the RUNTIME accumulator (`$__mw_head`), which
        # rides the same `$__committed` commit/abort discriminator as the static
        # entries — so it needs the teardown scaffold even when the ACTIVATION
        # body registered no transactional/compensation entry of its own. Gated
        # strictly on this component actually having a method-body witnessed
        # effect: a program without one emits byte-identically to before.
        needs_method_drain = bool(self.method_witnessed_externs)
        # issue #1979: a component whose provide methods register per-tool-call
        # COMPENSATIONS needs its own runtime accumulator (`$__mc_head`), which
        # rides the same `$__committed` discriminator and the same teardown
        # scaffold. Gated strictly on this component actually having a
        # method-body `emit` of a compensated extern: a program without one
        # emits byte-identically to before.
        needs_method_comp_drain = bool(self.method_compensated_externs)
        needs_teardown_scaffold = (needs_teardown_scaffold or needs_method_drain
                                   or needs_method_comp_drain)

        lines = [f";; Generated by the revl cordis-wasm backend (ir_version {self.ir_version}) — do not edit.",
                 f";; component {self.name}",
                 "(module"]
        lines.extend(self._realm_sections())
        lines.extend(self._teardown_section(abort_chain, len(phase1)))
        for (key, op), (param_wtys, result_wty) in sorted(self.imports.items()):
            # the coeffect ABI is one width per declared param/return: an `Int`
            # is an i64 *value*, a Str/List/record/variant/Opt/Result is an i32
            # *pointer* into this module's memory (the same canonical-ABI shape
            # the v3 functions tier uses). Truncating a value, or narrowing a
            # pointer, at the boundary would be the silent mismatch this guards.
            params = " ".join(f"(param {w})" for w in param_wtys)
            result = f" (result {result_wty})" if result_wty else ""
            sig = f" {params}" if params else ""
            lines.append(f'  (import "{_wat_string(self._import_module(key))}" "{_wat_string(op)}" (func {_uid("req", key, op)}{sig}{result}))')
        # item 173: the routed-require ABI. Per routed key called: a `live`
        # probe (`route:<key>.live(index) -> i32`, 1 iff that one realm has an
        # ACTIVE provider — the strict, no-parent-fallback liveness the emitted
        # selector polls) and one strict dispatch per op (`route:<key>.<op>`,
        # whose leading i32 param is the realm index the selector chose). A
        # routed key is deliberately NOT a `coeffect:<key>` import — it has no
        # single-realm provider — so it never enters the instantiation inject
        # set and the Router activates without waiting on a bare provider.
        for key in sorted(self.route_ops):
            lines.append(f'  (import "route:{key}" "live" '
                         f'(func {_uid("route_live", key)} (param i32) (result i32)))')
            for op in self.route_ops[key]:
                param_wtys, result_wty = self.route_imports[(key, op)]
                params = " ".join(f"(param {w})" for w in param_wtys)
                result = f" (result {result_wty})" if result_wty else ""
                sig = f" {params}" if params else ""
                lines.append(f'  (import "route:{key}" "{op}" '
                             f'(func {_uid("route_disp", key, op)} (param i32){sig}{result}))')
        if self._needs_record_import:
            # item 322 Slice 2: the durable-WAL framing channel. `record` takes
            # (seq, receiver_ptr, method_ptr, witness_ptr) — the runtime values
            # of one witnessed transactional discharge-descriptor — and the host
            # binds it (via `Runtime.host_provide("revl:wal", …)`) to a function
            # that reads the three Str pointers back and drains a JSONL record to
            # the durable host WAL. Emitted ONLY in record mode, so a normal
            # module's import section is byte-identical.
            lines.append(f'  (import "{_WAL_IMPORT_MODULE}" "record" '
                         '(func $revl_wal_record (param i32 i32 i32 i32)))')
        if self.uses_job:
            # the job id is an interned compile-time *tag*, not an Int value:
            # it stays i32, which is what the runtime's host op declares
            lines.append('  (import "host" "job_run" (func $host_job_run (param i32)))')
        # instance-parametric spawn ABI (docs/design-v2-instances.md). Each is
        # inert unless the component actually spawns/reads-config, so a
        # non-spawning program's import section is byte-identical to before.
        for field, wty in sorted(self.config_imports.items()):
            lines.append(f'  (import "config" "{field}" (func {_uid("config", field)} (result {wty})))')
        for target, param_wtys in sorted(self.spawn_imports.items()):
            params = " ".join(f"(param {w})" for w in param_wtys)
            sig = f" {params}" if params else ""
            lines.append(f'  (import "spawn:{target}" "new" (func {_uid("spawn", target)}{sig} (result i32)))')
        if self.uses_dispose:
            lines.append('  (import "dispose" "instance" (func $dispose_instance (param i32) (result i32)))')
        # instance-accessor ABI (docs/design-v2-instances.md "Instance accessor").
        # `s.<key>.method(..)` reads a provision back through a spawn handle: the
        # first param is the i32 handle (which realm to resolve `key` in), then
        # the method's own scalar params. Inert unless the component reads a
        # provision, so a non-accessor module's import section is byte-identical.
        for (component, key, op), (param_wtys, result_wty) in sorted(self.instance_imports.items()):
            method_params = " ".join(f"(param {w})" for w in param_wtys)
            sig = f" {method_params}" if method_params else ""
            result = f" (result {result_wty})" if result_wty else ""
            lines.append(
                f'  (import "instance:{component}" "{key}.{op}" '
                f'(func {_uid("inst", component, key, op)} (param i32){sig}{result}))')
        # item 289, the wasm tier's `host imports subset-of declared caps` leg:
        # every capability-bearing host import (`coeffect:<key>`, `route:<key>`)
        # names a required key. This holds BY CONSTRUCTION -- `_coeffect_op_spec`
        # and `_route_op_spec` refuse an unrequired key outright, so an import is
        # only ever created while lowering a `req` on a resolved `requires` key
        # -- and we re-assert it against the finished import set so a silent
        # emitter regression becomes a named refusal rather than an ungranted
        # host import. This leg is decidable only here: the wasm import set is
        # statically knowable, where a @py/@ts host body is G8-opaque.
        # the RENDERED addresses, not just their keys: `import_keys` below sees
        # `kv`, but what a host binds is `coeffect:<realm>/kv`, and the realm
        # half of the authority address exists in no key set the emitter keeps.
        import_modules = {self._import_module(key) for (key, _op) in self.imports}
        import_modules |= {f"route:{key}" for key in self.route_ops}
        if self._needs_record_import:
            import_modules.add(_WAL_IMPORT_MODULE)
        _assert_imports_within_requires(
            self.name,
            {key for (key, _op) in self.imports} | set(self.route_ops),
            set(self.requires),
            import_modules,
        )
        if needs_memory:
            lines.append('  (memory (export "memory") 1)')
            for offset, data in self.v3.data_segments:
                lines.append(f'  (data (i32.const {offset}) "{_wat_bytes(data)}")')
            lines.append(f"  (global $__hp (mut i32) (i32.const {self.v3.heap_start}))")
        lines.append("  (global $__step (mut i32) (i32.const 0))")
        if needs_teardown_scaffold:
            # item 243 Slice 2b (docs/design/teardown-contract.md): the
            # abort-vs-commit discriminator. The py reference tier reads "did
            # `drain` run" (backends/python/runtime.py, `Frame._committed`);
            # this tier's analogue is "did the body run to every segment" —
            # `activate_step` flips it the moment the LAST segment completes
            # without trapping (below), which a mid-activation trap never
            # reaches, so an abort leaves it 0 exactly like an unreached
            # `drain` does on py.
            lines.append("  (global $__committed (mut i32) (i32.const 0))")
            # the `deactivate_step` dispatch cursor (mirrors `$__step`'s role
            # for `activate_step`): one entry processed per call, so a
            # first-party host driver can catch a trap per entry and bound a
            # compensation's epoch/fuel individually (see `deactivate_step`
            # below).
            lines.append("  (global $__dstep (mut i32) (i32.const 0))")
        if needs_method_drain:
            # item 324: the per-tool-call witnessed accumulator. `$__mw_head` is
            # the newest-first linked list of method-registered inverse cells (0
            # == empty); `$__mw_count` is the live count, exported as `mw_live`
            # so a host can ENUMERATE the outstanding crossings (the wasm tier's
            # answer to the py WAL discharge descriptors). Both are
            # component-instance state: they come up empty and are torn down
            # with the instance, never shared across activations.
            lines.append("  (global $__mw_head (mut i32) (i32.const 0))")
            lines.append("  (global $__mw_count (mut i32) (i32.const 0))")
        if needs_method_comp_drain:
            # issue #1979: the per-tool-call COMPENSATION accumulator — the
            # same two-global shape as item 324's witnessed one above, for the
            # same reason: a provide method fires per request, so its
            # compensations cannot live in the activation-static `entries`
            # list. `$__mc_head` is the newest-first linked list of parked
            # compensations (0 == empty); `$__mc_count` is the live count,
            # exported as `mc_live` so a host can enumerate the outstanding
            # crossings. Component-instance state: it comes up empty and is
            # torn down with the instance.
            lines.append("  (global $__mc_head (mut i32) (i32.const 0))")
            lines.append("  (global $__mc_count (mut i32) (i32.const 0))")
        for glob, glob_ty in self.globals:
            zero = "i64.const 0" if glob_ty == "i64" else "i32.const 0"
            lines.append(f"  (global {glob} (mut {glob_ty}) ({zero}))")

        # activate_step: one iteration per body segment (paper §4.3.2)
        lines.append(f'  (func (export "activate_step") (result i32){activation_decls}')
        total = len(segments)
        for i, seg in enumerate(segments):
            more = 1 if i + 1 < total else 0
            lines.append(f"    (if (i32.eq (global.get $__step) (i32.const {i}))")
            lines.append("      (then")
            lines.append(f"      {seg}")
            lines.append(f"      (global.set $__step (i32.const {i + 1}))")
            if more == 0 and needs_teardown_scaffold:
                # the body ran to its last segment without trapping — a clean
                # unload, an implicit commit until item 245's explicit commit
                # UX lands (docs/design/teardown-contract.md "Commit path").
                # A mid-activation trap never reaches this line, so an abort
                # leaves `$__committed` at its default 0. Gated: nothing
                # reads `$__committed` unless this component actually
                # registers a transactional/compensation entry (see
                # `needs_teardown_scaffold`, above).
                lines.append("      (global.set $__committed (i32.const 1))")
            lines.append(f"      (return (i32.const {more}))))")
        if total == 0 and needs_teardown_scaffold:
            # an empty body has nothing to complete, so it is trivially a
            # clean commit the first time `activate_step` is called.
            lines.append("    (global.set $__committed (i32.const 1))")
        lines.append("    (i32.const 0))")

        if not needs_teardown_scaffold:
            # the legacy single-pass accumulator, byte-identical to every
            # emission before this slice: no witnessed/compensation entry
            # means every entry is a `bracket`, and a bracket replays on
            # commit and abort alike, so there is nothing for a commit/abort
            # split (or a `committed()` export, which nothing here would ever
            # need to call) to distinguish.
            lines.append(f'  (func (export "deactivate"){activation_decls}')
            if entries:
                for entry in reversed(entries):
                    lines.append(f"    (if (i32.ge_s (global.get $__step) (i32.const {entry['index']}))")
                    lines.append("      (then")
                    lines.append(f"      {entry['wat']}))")
            else:
                lines.append("    nop")
            lines.append("  )")
            lines.extend(provide_funcs)
            return self._tail(lines, needs_memory, needs_arith, rendered, fn_defs)

        # committed: lets a first-party host driver read the commit/abort
        # discriminator directly, rather than re-deriving it from `$__step`
        # against the segment count it would otherwise have to track itself.
        lines.append('  (func (export "committed") (result i32) (global.get $__committed))')

        if needs_method_drain or needs_method_comp_drain:
            # item 324: the abort seam (py's `Frame.abort()`) and the
            # enumeration surface (py's WAL discharge descriptors).
            #
            # `abort` flips a component that ALREADY activated cleanly back to
            # not-committed, so its next `deactivate` reverts the per-tool-call
            # mutations instead of committing them. Activation sets
            # `$__committed = 1` on its last segment (a clean load), and every
            # per-request mutation runs AFTER that; without this seam a later
            # `deactivate` would always find `$__committed == 1` and discharge
            # them. A session-level reject (item 245's explicit commit/abort UX
            # is the eventual driver) calls `abort` first; the same flip also
            # replays any activation-body transactional entries, so the whole
            # activation reverts all-or-nothing. Idempotent.
            #
            # issue #1979: the seam is needed by the method-compensation
            # accumulator for exactly the same reason — a compensation parked
            # by a per-request `emit` is only replayed when `$__committed` is
            # flipped back, so a component that has one but no item-324
            # mutation gets the seam too.
            lines.append('  (func (export "abort") (global.set $__committed (i32.const 0)))')
            if needs_method_drain:
                # `mw_live` is how a host enumerates the outstanding per-tool-call
                # crossings — one per registered inverse still parked, the wasm
                # analogue of reading the WAL discharge descriptors. It counts UP as
                # calls register and back DOWN as the abort drain replays them, so
                # after a clean abort it reads 0 (no rollback residue) and after a
                # commit it holds the count of discharged deliverables.
                lines.append('  (func (export "mw_live") (result i32) (global.get $__mw_count))')
            if needs_method_comp_drain:
                # issue #1979: the same enumeration surface for the compensation
                # accumulator — one per compensated per-tool-call `emit` still
                # parked. The issued demonstration reads it to show a compensation
                # registered as side-effect-free (the emit still fires) and that
                # the abort drain brings it back to 0.
                lines.append('  (func (export "mc_live") (result i32) (global.get $__mc_count))')

        # deactivate_step / deactivate: the two-phase accumulator (docs/
        # design/teardown-contract.md). One LIFO stack, three entry kinds
        # (bracket/transactional/compensation); `deactivate_step` processes
        # exactly one entry per call — the same per-call idiom `activate_step`
        # already uses — so a first-party host driver can: (a) catch a trap
        # per entry and continue to the next (Phase-1 "continue-and-record",
        # as far as core wasm's no-exceptions model allows: a trap still
        # aborts whatever is LEFT of the CURRENT entry's own call, but not the
        # entries before or after it, unlike the old single-pass `deactivate`
        # where one trap silently dropped everything downstream); and (b) arm
        # a wasmtime epoch deadline or fuel budget around exactly one
        # compensation call at a time (the per-tier bound table: "wasm: guest
        # code yes [preemption]" — a real capability once a host arms it,
        # which is what this per-entry export makes possible; host IMPORTS in
        # flight are still not preemptible, stated honestly, since an epoch/
        # fuel check only fires in guest code). `commit_chain`/`abort_chain`
        # are computed once, above, next to `_teardown_section`.

        def _dispatch(items: list[dict[str, Any]]) -> list[str]:
            out: list[str] = []
            total_items = len(items)
            for k, entry in enumerate(items):
                more = 1 if k + 1 < total_items else 0
                out.append(f"      (if (i32.eq (global.get $__dstep) (i32.const {k}))")
                out.append("        (then")
                # advance the cursor BEFORE running the entry: core wasm has
                # no catch, so a trap inside `entry['wat']` aborts this call
                # with `$__dstep` already past this slot. That is what makes
                # a first-party host driver's per-call retry land on the NEXT
                # entry rather than re-attempting the one that just failed —
                # continue-and-record (docs/design/teardown-contract.md),
                # achieved by the caller, one call per entry, never by this
                # function looping past its own trap.
                out.append(f"        (global.set $__dstep (i32.const {k + 1}))")
                out.append(f"        (if (i32.ge_s (global.get $__step) (i32.const {entry['index']}))")
                out.append("          (then")
                out.append(f"          {entry['wat']}))")
                out.append(f"        (return (i32.const {more}))))")
            return out

        lines.append(f'  (func $deactivate_step (export "deactivate_step") (result i32){activation_decls}')
        lines.append("    (if (global.get $__committed)")
        lines.append("      (then")
        lines.extend(_dispatch(commit_chain))
        lines.append("    ))")
        lines.append("    (if (i32.eqz (global.get $__committed))")
        lines.append("      (then")
        if needs_method_comp_drain:
            # issue #1979: drain the RUNTIME method-compensation accumulator
            # first — these are the newest entries of all (registered per tool
            # call, after activation) and a compensation is a Phase-2 kind, so
            # component-level LIFO replays them ahead of item 324's method
            # inverses and ahead of the static activation-body chain. One cell
            # per call; only when the list empties does control fall through.
            lines.extend(self._method_comp_drain(self.name))
        if needs_method_drain:
            # item 324: drain the RUNTIME method-witnessed accumulator first —
            # these are the newest inverses (registered per tool call, after
            # activation), so component-level LIFO replays them ahead of the
            # static activation-body chain. One cell per call; only when the
            # list empties does the static `abort_chain` dispatch run.
            lines.extend(self._method_drain(self.name))
        lines.extend(_dispatch(abort_chain))
        lines.append("    ))")
        lines.append("    (i32.const 0))")

        # deactivate: the legacy single-call teardown hook (unchanged export
        # name/signature, so an existing host — e.g. cordis-wasm's
        # `Runtime.unplug` — keeps working with no changes of its own): drive
        # `deactivate_step` to completion in one call. A trap from any entry
        # still aborts the rest of THIS call (core wasm has no catch/continue
        # across an internal `call`), exactly the substrate's pre-existing
        # all-or-nothing limitation — restated here, not newly introduced by
        # the phase split — so a host that wants genuine continue-and-record
        # or per-compensation epoch/fuel bounding should drive
        # `deactivate_step` itself instead of calling this export.
        lines.append('  (func (export "deactivate")')
        lines.append("    (loop $__teardown")
        lines.append("      (if (call $deactivate_step) (then (br $__teardown)))))")

        lines.extend(provide_funcs)
        return self._tail(lines, needs_memory, needs_arith, rendered, fn_defs)

    def _tail(self, lines: list[str], needs_memory: bool, needs_arith: bool,
             rendered: str, fn_defs: list[str]) -> str:
        """The helper preamble + closing paren every module shares, regardless
        of which `deactivate`/`deactivate_step` shape `_module` built above —
        factored out so the gated (no witnessed/compensation entry) early
        return and the normal path render this identically."""
        if needs_memory:
            lines.extend(self.v3._helper_funcs())
            # `$f64_to_str` is emitted only when a Float is actually rendered,
            # so a component that never interpolates a Float keeps a
            # byte-identical helper preamble (the v1 goldens are unchanged).
            if "$f64_to_str" in rendered:
                lines.append(self.v3._helper_f64_to_str())
            # The reader builtins are pulled in the same way — only when a
            # component actually reaches for one — so a component that never
            # splits/joins/searches keeps a byte-identical helper preamble.
            if "$str_index_of" in rendered:
                lines.append(self.v3._helper_str_index_of())
            # Str ordering and List.indexOf (issue #3145), same demand rule;
            # the `indexOf(v, from)` forms (issue #3512) likewise.
            for token, helper in (("$str_cmp", self.v3._helper_str_cmp),
                                  ("$list_index_of_str", self.v3._helper_list_index_of_str),
                                  ("$list_index_of_slot", self.v3._helper_list_index_of_slot),
                                  ("$str_index_from", self.v3._helper_str_index_from),
                                  ("$list_index_from_str", self.v3._helper_list_index_from_str),
                                  ("$list_index_from_slot", self.v3._helper_list_index_from_slot)):
                if token in rendered:
                    lines.append(helper())
            if "$str_split" in rendered:
                lines.append(self.v3._helper_str_split())
            if "$str_join" in rendered:
                lines.append(self.v3._helper_str_join())
            if "$str_of_code_point" in rendered:
                lines.append(self.v3._helper_str_of_code_point())
            if "$str_char_class" in rendered:
                lines.append(self.v3._helper_str_char_class())
            # item 432(d): one `$str_concat<k>` per template arity actually
            # rendered, on the same demand-driven rule.
            for k in _concat_arities(rendered):
                lines.append(self.v3._helper_str_concat_n(k))
        elif needs_arith:
            lines.extend(self.v3._arith_helper_funcs())
        # `%` on Float has no wasm instruction, so it calls `$f64_mod`; the
        # helper needs no linear memory, so it is pulled in independently of
        # the two branches above, and only when the body actually calls it.
        if "$f64_mod" in rendered:
            lines.append(self.v3._helper_f64_mod())
        lines.extend(fn_defs)
        lines.append(")")
        return "\n".join(lines) + "\n"


#: WAT that only appears when a value lives in linear memory. Scanning the
#: rendered body for these is what decides whether a component module declares
#: a memory at all — a scalar-only component declares none.
_MEMORY_TOKENS = (
    "$alloc", "$str_", "$list_", "$int_to_str",
    "i32.load", "i32.store", "i64.load", "i64.store", "memory.copy",
)

#: item 432(g): a fully-evaluated integer operand, exactly as this tier emits
#: one. Matching the emitted WAT (rather than the IR node) is what makes the
#: fold compositional for free: the left operand of `2 * 3 * 4` has already
#: become `(i64.const 6)` by the time the outer `*` is lowered.
_CONST_OPERAND = re.compile(r"^\((i64|i32)\.const (-?\d+)\)$")

#: The three operators that go through a CHECKED helper (`$int_add` and
#: friends), which is the whole reason folding pays here: each folded site
#: removes a call plus its overflow test. `/` and `%` are single native
#: instructions whose trap-on-zero (and `MIN / -1`) semantics this tier
#: deliberately leaves to wasm, so they are not folded.
_FOLDABLE_INT_OPS = {"+": operator.add, "-": operator.sub, "*": operator.mul}


def _fold_int_const(op: str, operand_ty: str, left: str, right: str) -> str | None:
    """item 432(g): `7 * 6` as `(i64.const 42)` instead of two constants and a
    call to the checked multiply.

    Returns the folded operand, or None to emit the call unchanged. It returns
    None for an operand that is not a literal constant of the right width, and
    -- deliberately -- for a constant expression that OVERFLOWS. Refusing an
    overflowing constant at compile time was the shape the audit proposed, but
    it would make this tier reject a program every other tier compiles and
    traps in at run time (docs/arithmetic.md pins the trap, not a refusal), so
    an overflowing fold is declined instead and the checked helper stays, which
    keeps the trap exactly where it was.
    """
    fold = _FOLDABLE_INT_OPS.get(op)
    if fold is None or operand_ty not in ("Int", "Int32"):
        return None
    width = "i64" if operand_ty == "Int" else "i32"
    lhs = _CONST_OPERAND.match(left.strip())
    rhs = _CONST_OPERAND.match(right.strip())
    if lhs is None or rhs is None:
        return None
    if lhs.group(1) != width or rhs.group(1) != width:
        return None
    value = fold(int(lhs.group(2)), int(rhs.group(2)))
    bits = 64 if width == "i64" else 32
    if not -(1 << (bits - 1)) <= value <= (1 << (bits - 1)) - 1:
        return None                       # keep the checked helper, and its trap
    return f"({width}.const {value})"


#: item 432(d): which k-ary `$str_concat<k>` helpers a rendered body actually
#: calls. Ascending so the emitted preamble order is a function of the module,
#: not of rendering order.
_CONCAT_N_CALL = re.compile(r"\(call \$str_concat(\d+)\)")


def _concat_arities(rendered: str) -> list[int]:
    return sorted({int(k) for k in _CONCAT_N_CALL.findall(rendered)})


#: The arithmetic helpers, which need no memory. All of them travel together
#: rather than being pulled in one at a time ($int32_add/sub/mul all call
#: $int32_narrow, and the i64 division family is one unit).
_ARITH_TOKENS = (
    "$int_add", "$int_sub", "$int_mul",
    "$int_div_floor", "$int_div_euclid", "$int_mod",
    "$int32_add", "$int32_sub", "$int32_mul", "$int32_narrow",
    # Float `round` / `round_to_int` (docs/arithmetic.md, "Float math").
    "$f64_round",
)


def _format_parts(template: str) -> list[tuple[str, Any]]:
    """Split a component `format` template into text/argument-index parts.

    The component dialect spells a template as ``"n=$0"`` plus an argument
    list; the v3 renderer wants ``interp`` parts. One function so the literal
    pooler and the node rewriter cannot disagree about the text segments.
    """
    parts: list[tuple[str, Any]] = []
    buffer: list[str] = []
    index = 0
    while index < len(template):
        char = template[index]
        if char == "$" and index + 1 < len(template) and template[index + 1].isdigit():
            end = index + 1
            while end < len(template) and template[end].isdigit():
                end += 1
            if buffer:
                parts.append(("text", "".join(buffer)))
                buffer = []
            parts.append(("arg", int(template[index + 1:end])))
            index = end
            continue
        buffer.append(char)
        index += 1
    if buffer:
        parts.append(("text", "".join(buffer)))
    return parts


#: Comparisons: same suffix on both widths, so the instruction is picked from
#: the *operand* type, not the result type (which is always Bool/i32).
_CMP_SUFFIX = {
    "==": "eq", "===": "eq", "!=": "ne", "!==": "ne",
    "<": "lt_s", ">": "gt_s", "<=": "le_s", ">=": "ge_s",
}
_BOOL_OPS = {"&&": "i32.and", "||": "i32.or"}
#: `Int` overflow *traps* (docs/arithmetic.md), and wasm has no checked
#: arithmetic, so `+`/`-`/`*` go through helpers that test for overflow and
#: execute `unreachable`. `%` cannot overflow into a wrong value: it traps
#: natively on a zero divisor, which is the fault every other tier gives.
_TRAPPING_INT_OPS = {"+": "call $int_add", "-": "call $int_sub", "*": "call $int_mul"}
#: Int32 `+ - *` trap at the i32 edge through their own checked helpers, the
#: same discipline as `Int` at half the width (docs/arithmetic.md).
_TRAPPING_INT32_OPS = {"+": "call $int32_add", "-": "call $int32_sub",
                       "*": "call $int32_mul"}
#: `/` is deliberately ABSENT: it is true division, so `Int / Int` is `Float`
#: (docs/arithmetic.md) and is lowered to `f64.div` over converted operands, not
#: to `i64.div_s` (which would answer a silent 3 for `7 / 2`). Integer division
#: is spelled `div_trunc` / `div_floor` / `div_euclid`. `%` over Int is
#: `i64.rem_s`, which traps at a zero divisor: the fault every tier gives.
_RAW_INT_OPS = {"%": "i64.rem_s"}
#: Int32 bitwise operators (item 366). wasm is the reference substrate: every
#: one is a single native i32 instruction, and both shifts mask the count to 5
#: bits (mod 32) exactly as the spec requires, so no count-masking is emitted
#: here. `>>` is `shr_s` — the arithmetic, sign-extending shift. `~` is unary
#: and handled in `_un_expr` (xor with -1). They never trap (bit patterns).
_BITWISE_INT32_OPS = {"&": "i32.and", "|": "i32.or", "^": "i32.xor",
                      "<<": "i32.shl", ">>": "i32.shr_s"}
_COMPARISON_OPS = frozenset(set(_CMP_SUFFIX) | set(_BOOL_OPS))
_BINARY_OPS = frozenset(set(_CMP_SUFFIX) | set(_BOOL_OPS)
                        | set(_TRAPPING_INT_OPS) | set(_RAW_INT_OPS)
                        | set(_BITWISE_INT32_OPS))


def _trap_free_operand(node: Any, type_of) -> bool:
    """True when `node` provably cannot trap, allocate or read memory on this
    tier, so evaluating it where the language would have skipped it is
    observationally identical to not evaluating it.

    One caller, one decision: whether a SHORT-CIRCUITED right operand (item
    458) may keep the strict single-instruction `i32.and`/`i32.or` form.  The
    branch is always the correct lowering; this only says whether the strict
    one is ALSO correct, so the answer is False for everything it has not been
    taught.  What it has been taught is a closed list — a constant, a local
    read, and `!`/comparison/logical combinations of those at the scalar widths
    (`kind` is `"var"` in the v3 fn IR and `"name"` on the component path, so
    both spellings are leaves here).  Arithmetic (the checked `+ - *`, the
    natively trapping `/ %`), an index, a field read, a call, a builtin, a
    `Str`/`List` operand (a memory load or an allocation), an interpolation and
    a nested `if`/`match` all answer False.

    `type_of` resolves a leaf's revl type and may raise `EmitError` for a name
    the caller cannot see; that is answered False, never propagated, because
    the caller's own lowering raises the accurate error a moment later.
    """
    if not isinstance(node, dict):
        return False
    kind = node.get("kind")
    if kind in ("lit", "var", "name"):
        try:
            return type_of(node) in ("Int", "Int32", "Bool")
        except EmitError:
            return False
    if kind == "un":
        return (node.get("op") == "!"
                and _trap_free_operand(node.get("operand"), type_of))
    if kind == "bin":
        op = node.get("op")
        if op not in _CMP_SUFFIX and op not in _BOOL_OPS:
            return False
        return (_trap_free_operand(node.get("left"), type_of)
                and _trap_free_operand(node.get("right"), type_of))
    return False


def _bin_instr(op: str, operand_ty: str | None) -> str | None:
    """The wasm instruction implementing `op` over `operand_ty` operands.

    Returns None when this tier has no single instruction for the combination
    (Str/List operands, `??`) — the caller then routes to the helper that does.
    """
    if op in _BOOL_OPS:
        return _BOOL_OPS[op] if operand_ty == "Bool" else None
    if op in _CMP_SUFFIX:
        if operand_ty == "Int":
            return f"i64.{_CMP_SUFFIX[op]}"
        if operand_ty in ("Bool", "Int32"):
            # Int32 comparisons are signed i32 (lt_s/…); Bool uses eq/ne only.
            return f"i32.{_CMP_SUFFIX[op]}"
        return None
    if op in _BITWISE_INT32_OPS:
        # Bitwise ops are Int32-only (docs/arithmetic.md); each is one native
        # i32 instruction, shifts self-mask the count to mod 32.
        return _BITWISE_INT32_OPS[op] if operand_ty == "Int32" else None
    if operand_ty == "Int32":
        # Only `+ - *` reach here for Int32 (docs/arithmetic.md): `/` yields
        # Float (lowered through f64) and `%` is Int-only.
        return _TRAPPING_INT32_OPS.get(op)
    if operand_ty != "Int":
        return None
    return _TRAPPING_INT_OPS.get(op) or _RAW_INT_OPS.get(op)


def _extern_wasm_body(ext: dict) -> str | None:
    """The `@wasm` body text of an extern, or None if it has none.

    An extern's implementation on a backend is the body tagged for that backend
    (`bodies.rs` on rust, `bodies.wasm` here); a `@wasm` body is raw WAT for the
    function's body, referencing each parameter as `$p_<name>` — the same
    spelling a v3 `fn` gives its params — and leaving the result on the stack.
    """
    body = (ext.get("bodies") or {}).get("wasm")
    return body if isinstance(body, str) else None


def _emit_extern_func(ext: dict, check_type) -> str:
    """Render a `@wasm`-bodied extern as an internal `(func $name …)`.

    Widths follow the same rule as every other value on this tier (`_wasm_ty`):
    an `Int` param/return is an i64 value, a `Float` an f64 value, and a
    Str/List/record/variant/Opt/Result an i32 pointer. `check_type` is the
    caller's lowerability gate so a Map/function-typed extern is refused the
    same way an ordinary value of that type is, rather than emitting an
    unvalidated body.
    """
    name = _ident(ext.get("name"), "extern name")
    body = (_extern_wasm_body(ext) or "").strip()
    # #3164: the body is raw WAT, so an extra `)` closes this function and the
    # fields after it are emitted at module scope (a `(start ...)` runs at
    # instantiation). Check the parens with WAT's own lexical rules.
    _body_lines, check_host_body = _host_body_scanner()
    check_host_body("wasm", body,
                    where=f"extern `{ext.get('name')}`", error=EmitError)
    decl: list[str] = []
    for param in ext.get("params") or []:
        pname = _ident(param.get("name"), f"extern {name}: parameter")
        ptype = param.get("type")
        check_type(ptype, f"extern {name}: param {pname}")
        if not _is_unit_type(ptype):
            decl.append(f"(param $p_{pname} {_wasm_ty(ptype)})")
    rtype = ext.get("returns")
    check_type(rtype, f"extern {name}: return")
    if not _is_unit_type(rtype):
        decl.append(f"(result {_wasm_ty(rtype)})")
    header = f"(func {_uid('fn', name)}"
    if decl:
        header += " " + " ".join(decl)
    return f"  {header}\n    {body or 'nop'})"


def _refuse_cross_module_compound(key: str, op: str, param_types: list,
                                  return_type: str | None, where: str) -> None:
    """Issue #1601: a compound value cannot cross a required service that
    another component of the composition provides.

    The consumer and the provider are separate cordis-wasm instances with
    separate linear memories, and the runtime forwards a coeffect call's
    arguments and result as the integers they are. A Str/List/record/variant/
    Opt/Result crosses as an address, so the other side read its OWN memory at
    the caller's address: measured, a three-element list arrived with length
    0, and an index into it trapped in `$list_slot`. The routed require
    (`_route_op_spec`) and the spawn instance accessor refuse this shape for
    the same reason; the plain require now does too. A key no component
    provides is left alone: cordis-wasm hands a host-provided coeffect the
    calling fiber, so the host can read the caller's memory."""
    compound = [f"param {i} is {ty!r}" for i, ty in enumerate(param_types)
                if not _is_unit_type(ty) and not _is_scalar_type(ty)]
    compound += ([f"the return is {return_type!r}"]
                 if not _is_unit_type(return_type) and not _is_scalar_type(return_type)
                 else [])
    if compound:
        raise EmitError(
            f"{where}: {key}.{op}: {compound[0]}, and only scalar (Int/Bool/Float) "
            f"values cross a service another component provides on this tier. "
            f"The provider is another module with its own linear memory and the runtime passes "
            f"a compound value as an address, so the other side would read its "
            f"own memory at that address (issue #1601). Pass scalars, keep the "
            f"compound value inside one component, or use a hosted backend")


def _is_untyped_empty_list(node: Any) -> bool:
    """An itemless list literal no annotation pinned (`let xs = []`)."""
    return (isinstance(node, dict) and node.get("kind") == "list"
            and not (node.get("items") or [])
            and not _is_list_type(node.get("expected")))


def _is_unit_type(ty: str | None) -> bool:
    return ty in (None, "Unit")


def _is_scalar_type(ty: str | None) -> bool:
    """A value that lives in a wasm register rather than in linear memory.

    (Was `_is_i32_type` while every value was an i32; an `Int` is an i64 and a
    `Float` an f64 now, so the question the callers actually ask — "does this
    cross a service boundary without a pointer?" — needed its own name.)
    """
    return ty in ("Int", "Bool", "Float")


def _is_list_type(ty: str | None) -> bool:
    return isinstance(ty, str) and ty.startswith("List[")


def _list_elem(ty: str) -> str:
    return ty[len("List[") : -1]


def _split_types(inner: str) -> list[str]:
    """Split top-level comma-separated type args, respecting `[]` nesting."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in inner:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current).strip())
    return parts


class _E:
    def __init__(self, wat: str, ty: str | None) -> None:
        self.wat = wat
        self.ty = ty


class _Scope:
    def __init__(self, slots: dict[str, str], types: dict[str, str | None]) -> None:
        self.slots = slots
        self.types = types


def _f64_literal(value: float) -> str:
    """The WAT `f64.const` payload for a Float literal, bit-exact.

    Python's `float.hex()` is the IEEE-754 hexadecimal form WAT accepts
    verbatim (`0x1.b1ae4d6e2ef50p+69`), so the constant that reaches wasmtime
    is the same 64-bit pattern the source named — no decimal round-trip, no
    ambiguity. NaN/Infinity never arrive here (they are computed, not
    written) — the frontend refuses a non-finite literal, and
    `_finite_float` re-states that invariant here rather than trusting it
    (issue #312).
    """
    return float.hex(_finite_float(value))


def _wat_bytes(data: bytes) -> str:
    parts: list[str] = []
    for byte in data:
        if byte == 0x22:
            parts.append("\\22")
        elif byte == 0x5C:
            parts.append("\\5c")
        elif 0x20 <= byte <= 0x7E:
            parts.append(chr(byte))
        else:
            parts.append(f"\\{byte:02x}")
    return "".join(parts)


def _assert_imports_within_requires(name: str, import_keys: set, require_keys: set,
                                    import_modules) -> None:
    """Item 289: `host imports subset-of declared caps` at the wasm tier.

    Every capability-bearing host import a component emits names a key it
    declares in `requires`. The emitter only ever adds one while lowering a
    `req` on a resolved key, so the import set is a subset of the declared
    capability surface BY CONSTRUCTION; this re-asserts the invariant against
    the finished set. A failure is an emitter regression, not an author error,
    so it names the leg that broke rather than pointing at the source.

    `import_modules` is the set of RENDERED import module names — the strings
    that actually land in the module's import section. The key check alone can
    only see `kv`; the address a host binds is `coeffect:<realm>/kv`, and the
    realm half never appears in `import_keys`. Checking the composed address is
    what makes this assertion cover the whole authority surface it claims to,
    rather than the half of it the emitter happens to key its own bookkeeping
    on.
    """
    extra = sorted(import_keys - require_keys)
    if extra:
        raise EmitError(
            f"least-authority (289): component {name!r} would import host "
            f"capability {extra[0]!r} it does not declare in `requires` -- the "
            f"wasm import set must be a subset of the declared capabilities "
            f"(host imports subset-of declared caps)")
    for module in sorted(import_modules):
        if not _CAPABILITY_ADDRESS_RE.fullmatch(module):
            raise EmitError(
                f"least-authority (289): component {name!r} would import host "
                f"capability under the address {module!r}, which is not a "
                f"capability address -- an address is "
                f"`<prefix>:[<realm>/]<key>` over ASCII letters, digits, `.`, "
                f"`_`, `-`, `:` and `/`, and {_REALM_LABEL_RULE}")
        prefix, _, rest = module.partition(":")
        if prefix not in ("coeffect", "route"):
            raise EmitError(
                f"least-authority (289): component {name!r} would import host "
                f"capability under the address {module!r}, whose prefix is "
                f"neither `coeffect:` nor `route:` -- only those two namespaces "
                f"carry a declared capability at this tier")
        if module == _WAL_IMPORT_MODULE:
            # the reserved durable-WAL framing channel (item 322 Slice 2): a
            # first-party host binding, not a declared capability, so it is not
            # in `requires` and is not keyed by a realm.
            continue
        realm, sep, key = rest.partition("/")
        if not sep:
            realm, key = "", rest
        elif not _REALM_LABEL_RE.fullmatch(realm):
            raise EmitError(
                f"least-authority (289): component {name!r} would import host "
                f"capability {key!r} in realm {realm!r} -- {_REALM_LABEL_RULE}")
        if key not in require_keys:
            raise EmitError(
                f"least-authority (289): component {name!r} would import host "
                f"capability {key!r} it does not declare in `requires` (address "
                f"{module!r}) -- the wasm import set must be a subset of the "
                f"declared capabilities (host imports subset-of declared caps)")


def test_export_names(tests: list) -> list[tuple[str, str]]:
    """The deterministic wasm export for each `test` block, in document order.

    A test name is free-form source text ("add works"); an export name must be
    a wasm identifier, so it is slugified (`revl_test_add_works`) with a
    counter suffix on collision — deterministically, so the host-side test
    runner (`src/revl/test.py run_wasm`) can compute the same list from the IR
    alone and invoke each export by name.
    """
    used: set[str] = set()
    out: list[tuple[str, str]] = []
    for test in tests or []:
        base = re.sub(r"[^A-Za-z0-9_]", "_", str(test.get("name") or "test"))
        if not base or base[0].isdigit():
            base = f"test_{base}"
        name = f"revl_test_{base}"
        counter = 0
        while name in used:
            counter += 1
            name = f"revl_test_{base}_{counter}"
        used.add(name)
        out.append((test.get("name"), name))
    return out


class _V3Emitter:
    """IR v3 types + pure functions -> a standalone WAT module.

    `Int` is i64 (docs/arithmetic.md: 64-bit two's complement, overflow traps);
    Bool is i32, and every linear-memory *address* is i32 because wasm32
    addressing is. Str/List/record values use the canonical-ABI-shaped linear
    memory representation: a u32 length/count prefix followed by bytes (Str) or
    by one 8-byte slot per element/field. The emitted module exports its
    memory, so a host can read string/list/record results without an object
    model.
    """

    def __init__(self, types: dict, functions: list, externs: list, tests: list) -> None:
        self.types = types or {}
        self.all_types = dict(self.types)
        self.functions = functions or []
        self.externs = externs or []
        self.tests = tests or []
        self.fn_names = {fn.get("name") for fn in self.functions}
        self.fn_sigs = {
            fn.get("name"): {
                "params": [p.get("type") for p in (fn.get("params") or [])],
                "returns": fn.get("returns"),
            }
            for fn in self.functions
        }
        # a @wasm-bodied extern is a callable too: it lowers to an internal
        # `(func $name …)` (see `_emit_extern_func`), so its call site resolves
        # the same way a `fn` call does — through this signature table.
        self.extern_sigs = {
            ext.get("name"): {
                "params": [p.get("type") for p in (ext.get("params") or [])],
                "returns": ext.get("returns"),
            }
            for ext in self.externs
            if _extern_wasm_body(ext) is not None
        }
        # An extern DECLARED in the composition but carrying no `@wasm` body is
        # not "an unknown callee": it is a named thing this tier cannot do. The
        # py/ts/go/java/rs emitters all refuse such a call by NAME, stating the
        # tiers that do carry a body; before this, wasm answered "callee 'x' is
        # not a lowerable function", which reads like a typo and hides which
        # tiers the composition can still target. Mapping name -> the tiers that
        # DO have one lets the call sites say the same sentence the other five
        # say. (item 459 F6: `stdlib/asset.rvl`'s runtime asset read is py+ts,
        # and a wasm target must be told that rather than left guessing.)
        self.extern_tiers_elsewhere = {
            ext.get("name"): sorted(set(ext.get("bodies") or {})
                                    | set(ext.get("refs") or {}))
            for ext in self.externs
            if _extern_wasm_body(ext) is None
        }
        self.literal_offsets: dict[str, int] = {}
        self.data_segments: list[tuple[int, bytes]] = []
        self.heap_start = 0
        self._anon = 0
        self._tmp = "__revl_tmp"
        # A single scratch pointer clobbers itself when one allocation nests
        # inside another (a record/list/variant used as a field, element, or
        # payload of another one). Hand out a *distinct* scratch per active
        # nesting depth instead: siblings reuse a name (safe — they don't
        # overlap in time), a nested allocation gets a deeper one. Depth 0
        # keeps the historical `__revl_tmp` name so non-nested output — and the
        # goldens — stay byte-identical.
        self._tmp_stack: list[str] = []
        self._tmp_extra: set[str] = set()
        # wasm local name (already prefixed: `l_x`, `ap_v_1`, `msc_2`, …) ->
        # wasm value type. Populated while a body is lowered, because that is
        # the first moment a binding's revl type is known; the `(local …)`
        # declarations are rendered from it afterwards. Everything not recorded
        # here is a pointer or an internal counter, hence i32.
        self._local_types: dict[str, str] = {}

    def _declare_local(self, name: str, ty: str | None, where: str) -> None:
        """Record the wasm width of a local. Idempotent; conflicts are fatal."""
        wasm = _wasm_ty(ty)
        previous = self._local_types.get(name)
        if previous is not None and previous != wasm:
            raise EmitError(
                f"{where}: `{name}` is bound to both a {previous} and a {wasm} "
                f"value on different paths — a wasm local has one type, so this "
                f"tier cannot hold that binding; split it into two names"
            )
        self._local_types[name] = wasm

    def _local_decl(self, name: str) -> str:
        return f" (local ${name} {self._local_types.get(name, 'i32')})"

    def _reset_tmp_pool(self) -> None:
        self._tmp_stack = []
        self._tmp_extra = set()

    def _acquire_tmp(self) -> str:
        depth = len(self._tmp_stack)
        name = self._tmp if depth == 0 else f"{self._tmp}_n{depth}"
        if depth != 0:
            self._tmp_extra.add(name)
        self._tmp_stack.append(name)
        return name

    def _release_tmp(self) -> None:
        self._tmp_stack.pop()

    # -- type layouts (documentation) ----------------------------------------

    def _type_comments(self) -> list[str]:
        if not self.types:
            return []
        lines = ["  ;; --- record/variant layouts (docs/syntax-2.0.md §2) ---"]
        for name, spec in self.types.items():
            name = _ident(name, "type name")
            if spec.get("kind") == "record":
                fields = " ".join(
                    f"{_ident(field, 'record field')}:{ftype}"
                    for field, ftype in (spec.get("fields") or {}).items()
                )
                lines.append(f"  ;; @record {name} {{ {fields} }}")
            else:
                lines.append(f"  ;; @variant {name} (tagged union layout)")
                for case in spec.get("cases") or []:
                    cname = _ident(case.get("name"), "case name")
                    payload = case.get("payload") or "unit"
                    lines.append(f"  ;;   case {cname}: {payload}")
        return lines

    def _refuse_bodyless_extern(self, name: str, where: str) -> None:
        """Refuse a call to a DECLARED extern that has no `@wasm` body, by name.

        Same sentence the other five emitters give, so "this tier cannot do that"
        never arrives spelled as "that name does not exist". Returns quietly when
        `name` is not a declared extern, leaving the caller's generic
        unknown-callee refusal in place.

        EVERY statement here is on a refusal path, which is why it is recorded in
        tests/fixtures/selfhost_uncovered_lines.json rather than covered: the
        byte-agreement corpus is documents the reference EMITS, and any input
        that reaches this line makes it raise. The refusal itself is pinned by
        tests/test_selfhost_emit_wasm.py::test_reference_refuses_a_bodyless_extern_by_name.
        """
        available = self.extern_tiers_elsewhere.get(name)
        if available is not None:
            raise EmitError(
                f"{where + ': ' if where else ''}extern `{name}` has no @wasm "
                f"body \u2014 not portable to this backend "
                f"(available: {', '.join(available) or 'none'})")

    def _unsupported_comments(self) -> list[str]:
        # only externs with no @wasm body are unsupported now; a @wasm-bodied
        # one is emitted as a real `(func $name …)` in `emit()`.
        bodyless = [ext for ext in self.externs if _extern_wasm_body(ext) is None]
        if not bodyless:
            return []
        names = ", ".join(_ident(ext.get("name"), "extern name") for ext in bodyless)
        return [f"  ;; unsupported on this tier: externs {names} (no @wasm body)"]

    def _extern_funcs(self) -> list[str]:
        """The @wasm-bodied externs, rendered as internal functions."""
        return [_emit_extern_func(ext, self._check_type)
                for ext in self.externs if _extern_wasm_body(ext) is not None]

    # -- type/layout helpers --------------------------------------------------

    def _check_type(self, ty: str | None, where: str) -> None:
        if ty in (None, "Unit", "Int", "Int32", "Bool", "Str", "Bytes", "Float"):
            return
        if _is_fn_type(ty):
            raise EmitError(
                f"{where}: a declared function type ({ty}) is not lowerable on "
                "this tier — the emitted module is wasm MVP with no closures "
                "and no function references, so a function value has no "
                "representation. Arrows called where they are bound still "
                "lower: they are inlined at the call site "
                "(`_inline_arrow`). See docs/function-types.md."
            )
        if _is_list_type(ty):
            self._check_type(_list_elem(ty), f"{where}: list element")
            return
        spec = self.all_types.get(ty)
        if spec is not None and spec.get("kind") == "record":
            # only function-typed fields are inspected here: the rest of the
            # record surface is checked where the field is actually read, and
            # widening this into a full field sweep is a separate change
            for fname, ftype in (spec.get("fields") or {}).items():
                if _is_fn_type(ftype):
                    self._check_type(ftype, f"{where}: field {fname!r} of {ty!r}")
            return
        # tagged unions (user variants, Opt, Result) lower to a two-slot
        # [u32 tag][pad][payload] cell — the payload is one 8-byte slot (an
        # Int/Bool value or a pointer). Check payloads are themselves lowerable.
        layout = self._tagged_layout(ty)
        if layout is not None:
            for _case, payload in layout:
                if payload is not None:
                    self._check_type(payload, f"{where}: payload of {ty!r}")
            return
        raise EmitError(
            f"{where}: type {ty!r} is not lowerable — this tier supports "
            f"Int/Int32/Float/Bool/Str/Bytes/List/record/variant/Opt/Result values"
        )

    def _record_fields(self, ty: str | None) -> dict[str, str] | None:
        spec = self.all_types.get(ty or "")
        if spec is None or spec.get("kind") != "record":
            return None
        return spec.get("fields") or {}

    def _tagged_layout(self, ty: str | None) -> list[tuple[str, str | None]] | None:
        """Cases of a tagged union in tag order — (case_name, payload_type).
        User variants come from the type table; Opt/Result are built in. The
        tag is the case's index; the payload is one i32 slot (0 if None)."""
        if not ty:
            return None
        spec = self.all_types.get(ty)
        if spec is not None and spec.get("kind") == "variant":
            return [(c["name"], c.get("payload")) for c in spec.get("cases") or []]
        head = ty[: ty.index("[")] if "[" in ty else ty
        args = _split_types(ty[ty.index("[") + 1: ty.rindex("]")]) if "[" in ty else []
        if head == "Opt" and len(args) == 1:
            return [("None", None), ("Some", args[0])]
        if head == "Result" and len(args) == 2:
            return [("Ok", args[0]), ("Err", args[1])]
        return None

    def _tag_of(self, ty: str | None, case: str) -> int:
        layout = self._tagged_layout(ty) or []
        for index, (name, _payload) in enumerate(layout):
            if name == case:
                return index
        raise EmitError(f"case {case!r} is not a case of {ty!r}")

    def _anon_record(self, fields: list[tuple[str, str]]) -> str:
        self._anon += 1
        name = f"__revl_record{self._anon}"
        self.all_types[name] = {
            "params": [],
            "kind": "record",
            "fields": {field: ftype for field, ftype in fields},
        }
        return name

    def _collect_string_literals(self, roots: list | None = None,
                                 extra: list | None = None) -> None:
        """Pool every string constant reachable from `roots` into data.

        `extra` seeds additional literals that no node in `roots` carries — the
        item 322 record channel's receiver/method names, which are read off the
        witnessed extern's declaration (not spelled anywhere in the body), so
        `_str_ptr` can name their pooled offset when it frames a descriptor.

        `roots` defaults to this module's function bodies PLUS its `test`
        bodies — the tests are lowered later (as exported `revl_test_*`
        functions) but their string literals, template text segments and
        checked-division Err messages pool through the same `_str_ptr`, so
        they must be collected here or lowering a test raises "string
        literal … was not pooled". The component path passes its own set
        (its body plus only the functions it calls) so a component module
        carries just the data it can reach.
        """
        seen: dict[str, None] = {}

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("kind") == "lit" and isinstance(node.get("value"), str):
                    seen.setdefault(node["value"], None)
                if node.get("method") in _CHECKED_FORMS:
                    # the total forms carry their Err reasons from the
                    # emitter, not from a literal in the source — pool them
                    # here so `_str_ptr` can name them at lowering time. The
                    # division forms carry a second one for `Int.MIN / -1`,
                    # which has no representable quotient; the arithmetic
                    # forms carry only the overflow reason.
                    if node.get("method") in _CHECKED_DIVS:
                        seen.setdefault(_DIV_ZERO_MSG, None)
                    if node.get("method") != "checked_mod":
                        seen.setdefault(_INT_OVERFLOW_MSG, None)
                if node.get("kind") == "interp":
                    # template text segments are string literals too
                    for part_kind, part in node.get("parts") or []:
                        if part_kind == "text":
                            seen.setdefault(part, None)
                if node.get("kind") == "format":
                    # the component dialect's template: same text, other shape
                    for part_kind, part in _format_parts(node.get("template") or ""):
                        if part_kind == "text":
                            seen.setdefault(part, None)
                for child in node.values():
                    walk(child)
            elif isinstance(node, list):
                for child in node:
                    walk(child)

        if roots is None:
            roots = ([fn.get("body") for fn in self.functions]
                     + [t.get("body") or [] for t in self.tests])
        for root in roots:
            walk(root)
        for value in extra or []:
            seen.setdefault(value, None)
        offset = 0
        for value in seen:
            raw = value.encode("utf-8")
            data = len(raw).to_bytes(4, "little") + raw
            self.literal_offsets[value] = offset
            self.data_segments.append((offset, data))
            offset = _align4(offset + len(data))
        # a string is a u32 length followed by bytes, so the pool itself only
        # needs 4-byte alignment; the heap above it hands out 8-byte slots, so
        # the first allocation has to start 8-aligned for `$alloc` to keep it
        self.heap_start = _align8(offset)

    def _str_ptr(self, value: str) -> str:
        offset = self.literal_offsets.get(value)
        if offset is None:
            raise EmitError(f"internal: string literal {value!r} was not pooled")
        return f"(i32.const {offset})"

    # -- the 8-byte value slot ------------------------------------------------
    #
    # Record fields, list elements and a tagged cell's payload all live in a
    # slot of `_SLOT` bytes, always read and written as an i64. An `Int` sits
    # there natively; a Bool or a pointer is zero-extended on the way in and
    # wrapped on the way out, so the same eight bytes are in the slot whichever
    # of the two views is taken. Doing it that way (rather than an `i32.store`
    # that leaves the high half untouched) means a slot whose element type the
    # emitter could not pin down — an `Any` variant payload, say — still reads
    # back the value that was written instead of half of it plus whatever the
    # allocator last left there.

    @staticmethod
    def _slot_value(value: str, ty: str | None) -> str:
        """The i64 bit pattern a slot holds for a value of revl type `ty`.

        Slots are uniformly 8 bytes. `Int` already is that width; `Float` is
        stored as its IEEE-754 bit pattern (`i64.reinterpret_f64`), which is
        lossless and round-trips through `_slot_load`; a Bool, Int32, or
        pointer is zero-extended.
        """
        if ty == "Int":
            return value
        if ty == "Float":
            return f"(i64.reinterpret_f64 {value})"
        return f"(i64.extend_i32_u {value})"

    @staticmethod
    def _slot_load(address: str, ty: str | None) -> str:
        load = f"(i64.load {address})"
        if ty == "Float":
            return f"(f64.reinterpret_i64 {load})"
        return load if ty == "Int" else f"(i32.wrap_i64 {load})"

    def _slot_store(self, address: str, value: str, ty: str | None) -> str:
        return f"(i64.store {address} {self._slot_value(value, ty)})"


    # -- linear-memory runtime helpers ---------------------------------------

    def _helper_funcs(self) -> list[str]:
        return [
            self._helper_heap_exhausted(),
            self._helper_heap_grow(),
            self._helper_alloc(),
            self._helper_alloc_str(),
            self._helper_record_clone(),
            self._helper_int_to_str(),
            self._helper_str_concat(),
            self._helper_str_eq(),
            self._helper_str_slice(),
            self._helper_str_char_at(),
            self._helper_str_char_code_at(),
            self._helper_str_cp_length(),
            self._helper_str_cp_offset(),
            self._helper_str_cp_offset_strict(),
            self._helper_str_cp_slice(),
            self._helper_str_cp_char_at(),
            self._helper_str_cp_char_code_at(),
            self._helper_str_starts_with(),
            self._helper_str_ends_with(),
            self._helper_str_to_int(),
        ] + self._arith_helper_funcs() + [
            self._helper_list_push(),
            self._helper_list_concat(),
            self._helper_list_slice(),
            self._helper_list_slot(),
        ]

    def _arith_helper_funcs(self) -> list[str]:
        """The helpers that need no linear memory — checked `+ - *` and the
        three named integer divisions. Kept separate so a component that does
        arithmetic and nothing else still gets them (`_ARITH_TOKENS`)."""
        return [
            self._helper_int_add(),
            self._helper_int_sub(),
            self._helper_int_mul(),
            self._helper_int_div_floor(),
            self._helper_int_div_euclid(),
            self._helper_int_mod(),
            self._helper_int32_add(),
            self._helper_int32_sub(),
            self._helper_int32_mul(),
            self._helper_int32_narrow(),
            self._helper_f64_round(),
        ]

    def _helper_f64_round(self) -> str:
        # Float `round` (docs/arithmetic.md, "Float math"): a half rounds away
        # from zero, which `f64.nearest` (ties to even) does not. Truncate, and
        # step one away from zero when the dropped fraction is at least 0.5;
        # `f64.copysign` keeps the operand's sign on a zero result, and NaN and
        # the infinities pass through (their fraction is NaN, so no step).
        return """  (func $f64_round (param $x f64) (result f64)
    (local $t f64)
    (local.set $t (f64.trunc (local.get $x)))
    (if (f64.ge (f64.abs (f64.sub (local.get $x) (local.get $t))) (f64.const 0.5))
      (then (local.set $t (f64.add (local.get $t)
        (f64.copysign (f64.const 1) (local.get $x))))))
    (f64.copysign (local.get $t) (local.get $x)))"""

    def _helper_alloc(self) -> str:
        # `$n` is a byte count and the result is an address: both stay i32,
        # wasm32 addressing being 32-bit. The bump is rounded to 8 rather than
        # 4 so every allocation starts on an 8-byte slot boundary.
        #
        # item 432(e): the bump must not run off the end of the declared
        # memory. Every path that could hand back an address the module cannot
        # legally write is closed here rather than at the write:
        #   * the round-to-8 wrapping past 2^32 (a hostile `new_size` reaching
        #     this through `cabi_realloc`),
        #   * the bump itself wrapping past 2^32,
        #   * the bump crossing the current memory limit, which now GROWS
        #     ($__heap_grow) instead of returning an out-of-bounds address.
        # The fast-path guard is deliberately conservative: at a 65536-page
        # memory `(i32.shl (memory.size) 16)` is 0 and every allocation calls
        # $__heap_grow, which then finds nothing to do and returns. Being
        # over-eager there costs a call; being under-eager would cost a fault.
        return """  (func $alloc (param $n i32) (result i32)
    (local $p i32)
    (local $sz i32)
    (local $end i32)
    (local.set $sz
      (i32.and
        (i32.add (local.get $n) (i32.const 7))
        (i32.const -8)))
    (if (i32.lt_u (local.get $sz) (local.get $n))
      (then (call $__heap_exhausted)))
    (local.set $p (global.get $__hp))
    (local.set $end (i32.add (local.get $p) (local.get $sz)))
    (if (i32.lt_u (local.get $end) (local.get $p))
      (then (call $__heap_exhausted)))
    (if (i32.gt_u
          (local.get $end)
          (i32.shl (memory.size) (i32.const 16)))
      (then (call $__heap_grow (local.get $end))))
    (global.set $__hp (local.get $end))
    (local.get $p))"""

    def _helper_heap_grow(self) -> str:
        # Grow the memory so that byte `$end - 1` is addressable. The page
        # arithmetic is done in pages, never in bytes, so nothing here can
        # overflow: `$end >>> 16` is at most 65535 and the ceiling adds at
        # most 1, giving a want of at most 65536, exactly the wasm32 maximum.
        return """  (func $__heap_grow (param $end i32)
    (local $want i32)
    (local $have i32)
    (local.set $want
      (i32.add
        (i32.shr_u (local.get $end) (i32.const 16))
        (i32.ne
          (i32.and (local.get $end) (i32.const 65535))
          (i32.const 0))))
    (local.set $have (memory.size))
    (if (i32.le_u (local.get $want) (local.get $have))
      (then (return)))
    (if (i32.eq
          (memory.grow (i32.sub (local.get $want) (local.get $have)))
          (i32.const -1))
      (then (call $__heap_exhausted))))"""

    def _helper_heap_exhausted(self) -> str:
        # The refusal site. There is no error channel out of `cabi_realloc` or
        # out of $alloc -- the canonical ABI requires an allocator to return a
        # usable pointer or not to return -- so a host that caps this
        # instance's memory is answered with a deliberate trap at a function
        # whose NAME is the diagnosis. An operator reads
        # `__heap_exhausted` off the wasm backtrace instead of guessing at a
        # `memory fault at wasm address 0x10000`.
        return """  (func $__heap_exhausted
    (unreachable))"""

    def _helper_alloc_str(self) -> str:
        return """  (func $alloc_str (param $len i32) (result i32)
    (local $p i32)
    (local.set $p (call $alloc (i32.add (local.get $len) (i32.const 4))))
    (i32.store (local.get $p) (local.get $len))
    (local.get $p))"""

    def _helper_record_clone(self) -> str:
        # a fresh copy of the `$n` bytes of record at `$src`: the linear-memory
        # half of a functional record update, whose field stores follow inline
        return """  (func $record_clone (param $src i32) (param $n i32) (result i32)
    (local $p i32)
    (local.set $p (call $alloc (local.get $n)))
    (memory.copy (local.get $p) (local.get $src) (local.get $n))
    (local.get $p))"""

    def _helper_int_to_str(self) -> str:
        # The value is an i64 and the result is a string *address*, so this
        # helper straddles the split: `$n`/`$x`/`$d` are values, `$p`/`$i`/
        # `$len` are the address, the write cursor and a byte count.
        #
        # The digits are produced with unsigned division on the negated value,
        # which is what makes Int.MIN work: `0 - Int.MIN` wraps back to
        # Int.MIN, and Int.MIN read as unsigned is exactly its magnitude.
        return """  (func $int_to_str (param $n i64) (result i32)
    (local $neg i32)
    (local $x i64)
    (local $d i64)
    (local $len i32)
    (local $p i32)
    (local $i i32)
    (if (i64.eqz (local.get $n))
      (then
        (local.set $p (call $alloc_str (i32.const 1)))
        (i32.store8 (i32.add (local.get $p) (i32.const 4)) (i32.const 48))
        (return (local.get $p))))
    (local.set $neg (i64.lt_s (local.get $n) (i64.const 0)))
    (local.set $x (select
      (i64.sub (i64.const 0) (local.get $n))
      (local.get $n)
      (local.get $neg)))
    (local.set $len (i32.const 0))
    (local.set $d (local.get $x))
    (block (loop
      (br_if 1 (i64.eqz (local.get $d)))
      (local.set $len (i32.add (local.get $len) (i32.const 1)))
      (local.set $d (i64.div_u (local.get $d) (i64.const 10)))
      (br 0)))
    (local.set $p (call $alloc_str (i32.add (local.get $len) (local.get $neg))))
    (if (local.get $neg)
      (then (i32.store8 (i32.add (local.get $p) (i32.const 4)) (i32.const 45))))
    (local.set $i (i32.add (local.get $len) (local.get $neg)))
    (block (loop
      (br_if 1 (i64.eqz (local.get $x)))
      (local.set $i (i32.sub (local.get $i) (i32.const 1)))
      (i32.store8
        (i32.add (i32.add (local.get $p) (i32.const 4)) (local.get $i))
        (i32.wrap_i64
          (i64.add (i64.rem_u (local.get $x) (i64.const 10)) (i64.const 48))))
      (local.set $x (i64.div_u (local.get $x) (i64.const 10)))
      (br 0)))
    (local.get $p))"""

    def _helper_str_of_code_point(self) -> str:
        # Int.to_char (issue #2285): encode one Unicode scalar value as UTF-8
        # into a fresh Str of 1..4 bytes. Negative values, the surrogates
        # U+D800..U+DFFF and anything above U+10FFFF give the empty Str, the
        # same answer every tier gives. Emitted only when a body calls it, so
        # every other module keeps a byte-identical helper preamble.
        return """  (func $str_of_code_point (param $n i64) (result i32)
    (local $c i32)
    (local $p i32)
    (if (i32.or
          (i32.or (i64.lt_s (local.get $n) (i64.const 0))
                  (i64.gt_s (local.get $n) (i64.const 1114111)))
          (i32.and (i64.ge_s (local.get $n) (i64.const 55296))
                   (i64.le_s (local.get $n) (i64.const 57343))))
      (then (return (call $alloc_str (i32.const 0)))))
    (local.set $c (i32.wrap_i64 (local.get $n)))
    (if (i32.lt_u (local.get $c) (i32.const 128))
      (then
        (local.set $p (call $alloc_str (i32.const 1)))
        (i32.store8 (i32.add (local.get $p) (i32.const 4)) (local.get $c))
        (return (local.get $p))))
    (if (i32.lt_u (local.get $c) (i32.const 2048))
      (then
        (local.set $p (call $alloc_str (i32.const 2)))
        (i32.store8 (i32.add (local.get $p) (i32.const 4))
          (i32.or (i32.const 192) (i32.shr_u (local.get $c) (i32.const 6))))
        (i32.store8 (i32.add (local.get $p) (i32.const 5))
          (i32.or (i32.const 128) (i32.and (local.get $c) (i32.const 63))))
        (return (local.get $p))))
    (if (i32.lt_u (local.get $c) (i32.const 65536))
      (then
        (local.set $p (call $alloc_str (i32.const 3)))
        (i32.store8 (i32.add (local.get $p) (i32.const 4))
          (i32.or (i32.const 224) (i32.shr_u (local.get $c) (i32.const 12))))
        (i32.store8 (i32.add (local.get $p) (i32.const 5))
          (i32.or (i32.const 128)
            (i32.and (i32.shr_u (local.get $c) (i32.const 6)) (i32.const 63))))
        (i32.store8 (i32.add (local.get $p) (i32.const 6))
          (i32.or (i32.const 128) (i32.and (local.get $c) (i32.const 63))))
        (return (local.get $p))))
    (local.set $p (call $alloc_str (i32.const 4)))
    (i32.store8 (i32.add (local.get $p) (i32.const 4))
      (i32.or (i32.const 240) (i32.shr_u (local.get $c) (i32.const 18))))
    (i32.store8 (i32.add (local.get $p) (i32.const 5))
      (i32.or (i32.const 128)
        (i32.and (i32.shr_u (local.get $c) (i32.const 12)) (i32.const 63))))
    (i32.store8 (i32.add (local.get $p) (i32.const 6))
      (i32.or (i32.const 128)
        (i32.and (i32.shr_u (local.get $c) (i32.const 6)) (i32.const 63))))
    (i32.store8 (i32.add (local.get $p) (i32.const 7))
      (i32.or (i32.const 128) (i32.and (local.get $c) (i32.const 63))))
    (local.get $p))"""

    def _helper_f64_to_str(self) -> str:
        # Canonical Float -> Str, the ECMAScript `Number::toString` form
        # (docs/strings.md), for the subset this hand-written tier renders
        # *exactly* — never approximately:
        #   * NaN            -> "NaN"
        #   * +/- Infinity   -> "Infinity" / "-Infinity"
        #   * integer-valued finite floats with |x| < 2^63  -> the decimal
        #     integer, with no trailing ".0" and with -0.0 rendered "0"
        #     (`$int_to_str` produces exactly the digits ES prescribes for any
        #     integer < 1e21, and every integer < 2^63 is one).
        # A non-integer float, or |x| >= 2^63 (whose ES form is exponent
        # notation, e.g. `1e21` -> "1e+21"), needs a shortest-round-trip
        # decimal conversion (Grisu/Ryu class) that is not implemented here;
        # rather than emit a string that would *diverge* from the other tiers,
        # this path traps. That trap is the honest fence — the still-open half
        # of docs/strings.md §"Remaining wasm WAT work".
        #
        # "Infinity" is written as two i32 stores of its little-endian ASCII:
        # "Infi" = 0x69666e49, "nity" = 0x7974696e; "-Infinity" prepends 0x2d.
        return """  (func $f64_to_str (param $x f64) (result i32)
    (local $p i32)
    (if (f64.ne (local.get $x) (local.get $x))
      (then
        (local.set $p (call $alloc_str (i32.const 3)))
        (i32.store8 (i32.add (local.get $p) (i32.const 4)) (i32.const 78))
        (i32.store8 (i32.add (local.get $p) (i32.const 5)) (i32.const 97))
        (i32.store8 (i32.add (local.get $p) (i32.const 6)) (i32.const 78))
        (return (local.get $p))))
    (if (f64.eq (f64.abs (local.get $x)) (f64.const inf))
      (then
        (if (f64.lt (local.get $x) (f64.const 0))
          (then
            (local.set $p (call $alloc_str (i32.const 9)))
            (i32.store8 (i32.add (local.get $p) (i32.const 4)) (i32.const 45))
            (i32.store (i32.add (local.get $p) (i32.const 5)) (i32.const 0x69666e49))
            (i32.store (i32.add (local.get $p) (i32.const 9)) (i32.const 0x7974696e)))
          (else
            (local.set $p (call $alloc_str (i32.const 8)))
            (i32.store (i32.add (local.get $p) (i32.const 4)) (i32.const 0x69666e49))
            (i32.store (i32.add (local.get $p) (i32.const 8)) (i32.const 0x7974696e))))
        (return (local.get $p))))
    (if (i32.and
          (f64.eq (local.get $x) (f64.trunc (local.get $x)))
          (f64.lt (f64.abs (local.get $x)) (f64.const 0x1p+63)))
      (then (return (call $int_to_str (i64.trunc_f64_s (local.get $x))))))
    (unreachable))"""

    def _helper_f64_mod(self) -> str:
        # C fmod semantics, for `%` on Float (docs/arithmetic.md: `%` is the
        # truncated remainder, C fmod including a zero divisor, where it is NaN
        # rather than a fault). wasm has no f64 remainder instruction, and the
        # naive `a - trunc(a/b)*b` is not exact (it loses the low bits of a when
        # the quotient is large), so this is the binary long-division form:
        # scale |b| up to the largest power of two not exceeding |a|, then halve
        # it back down, subtracting whenever it fits. Every subtraction is
        # exact by Sterbenz's lemma (|a| stays below twice the current divisor),
        # so the result is the exact remainder, and `copysign` restores the
        # dividend's sign (including -0.0).
        return """  (func $f64_mod (param $a f64) (param $b f64) (result f64)
    (local $x f64) (local $y f64) (local $d f64)
    (if (f64.ne (local.get $a) (local.get $a))
      (then (return (f64.const nan))))
    (if (f64.eq (f64.abs (local.get $a)) (f64.const inf))
      (then (return (f64.const nan))))
    (if (f64.ne (local.get $b) (local.get $b))
      (then (return (f64.const nan))))
    (if (f64.eq (local.get $b) (f64.const 0))
      (then (return (f64.const nan))))
    (local.set $x (f64.abs (local.get $a)))
    (local.set $y (f64.abs (local.get $b)))
    (if (f64.lt (local.get $x) (local.get $y))
      (then (return (local.get $a))))
    (local.set $d (local.get $y))
    (block $scaled
      (loop $scale
        (br_if $scaled (f64.gt
          (f64.mul (local.get $d) (f64.const 2))
          (local.get $x)))
        (local.set $d (f64.mul (local.get $d) (f64.const 2)))
        (br $scale)))
    (block $done
      (loop $outer
        (br_if $done (f64.lt (local.get $x) (local.get $y)))
        (if (f64.ge (local.get $x) (local.get $d))
          (then (local.set $x (f64.sub (local.get $x) (local.get $d)))))
        (local.set $d (f64.mul (local.get $d) (f64.const 0.5)))
        (br $outer)))
    (f64.copysign (local.get $x) (local.get $a)))"""

    def _helper_str_concat(self) -> str:
        return """  (func $str_concat (param $a i32) (param $b i32) (result i32)
    (local $la i32)
    (local $lb i32)
    (local $p i32)
    (local.set $la (i32.load (local.get $a)))
    (local.set $lb (i32.load (local.get $b)))
    (local.set $p (call $alloc_str (i32.add (local.get $la) (local.get $lb))))
    (memory.copy
      (i32.add (local.get $p) (i32.const 4))
      (i32.add (local.get $a) (i32.const 4))
      (local.get $la))
    (memory.copy
      (i32.add (i32.add (local.get $p) (i32.const 4)) (local.get $la))
      (i32.add (local.get $b) (i32.const 4))
      (local.get $lb))
    (local.get $p))"""

    @staticmethod
    def _helper_str_concat_n(k: int) -> str:
        """item 432(d): the k-ary form of `$str_concat`, for k >= 3.

        One length pass, one `$alloc_str`, one `memory.copy` per part — the
        shape a competent wasm author writes for a k-part template literal.
        The pairwise left-fold this replaces allocated k-1 buffers and recopied
        the accumulated prefix at every step, so it moved O(k * n) bytes for a
        k-part template of total length n; this moves n.

        The length sum is a plain i32 add, exactly as the pairwise chain's was:
        a total that overflows i32 needs more than 4 GiB of parts, and the
        undersized `$alloc_str` that follows makes the first `memory.copy` run
        off the end of memory, which traps. The chain trapped on the same input
        (in `$alloc`), so the fence has not moved — an oversized concat is a
        trap either way, never a short string.
        """
        if k < 3:
            raise EmitError(f"internal: $str_concat{k} is $str_concat")
        params = " ".join(f"(param $a{i} i32)" for i in range(k))
        lines = [
            "  ;; item 432(d): one concat per template literal — one length",
            "  ;; pass, one allocation, one copy per part.",
            f"  (func $str_concat{k} {params} (result i32)",
        ]
        lines += [f"    (local $l{i} i32)" for i in range(k)]
        lines += ["    (local $p i32)", "    (local $o i32)"]
        lines += [f"    (local.set $l{i} (i32.load (local.get $a{i})))"
                  for i in range(k)]
        total = "(local.get $l0)"
        for i in range(1, k):
            total = f"(i32.add {total} (local.get $l{i}))"
        lines.append(f"    (local.set $p (call $alloc_str {total}))")
        lines.append("    (local.set $o (i32.add (local.get $p) (i32.const 4)))")
        for i in range(k):
            lines.append(
                f"    (memory.copy (local.get $o) "
                f"(i32.add (local.get $a{i}) (i32.const 4)) (local.get $l{i}))")
            if i < k - 1:
                lines.append(
                    f"    (local.set $o (i32.add (local.get $o) (local.get $l{i})))")
        lines.append("    (local.get $p))")
        return "\n".join(lines)

    def _helper_str_eq(self) -> str:
        return """  (func $str_eq (param $a i32) (param $b i32) (result i32)
    (local $n i32)
    (local $i i32)
    (local.set $n (i32.load (local.get $a)))
    (if (i32.ne (local.get $n) (i32.load (local.get $b)))
      (then (return (i32.const 0))))
    (local.set $i (i32.const 0))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
        (if (i32.ne
              (i32.load8_u (i32.add (i32.add (local.get $a) (i32.const 4)) (local.get $i)))
              (i32.load8_u (i32.add (i32.add (local.get $b) (i32.const 4)) (local.get $i))))
          (then (return (i32.const 0))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $loop)))
    (i32.const 1))"""

    def _helper_str_char_class(self) -> str:
        # Single-character ASCII classification (item 233, docs/stdlib-2.0.md
        # §Str.is_alnum): `$class` 0 = digit, 1 = alpha, 2 = alnum, 3 = space. The receiver
        # must be exactly one ASCII byte (a multi-byte code point is in no
        # class), so an empty or longer receiver answers 0 — false, never a
        # fault, same as the hosted tiers' inline forms. Str and Bytes share
        # the layout (u32 byte length at offset 0, payload at offset 4), so one
        # helper serves both.
        return """  (func $str_char_class (param $s i32) (param $class i32) (result i32)
    (local $len i32) (local $b i32)
    (local.set $len (i32.load (local.get $s)))
    (if (i32.ne (local.get $len) (i32.const 1))
      (then (return (i32.const 0))))
    (local.set $b (i32.load8_u (i32.add (local.get $s) (i32.const 4))))
    (if (i32.eq (local.get $class) (i32.const 0))
      (then (return (i32.and (i32.ge_u (local.get $b) (i32.const 48))
                             (i32.le_u (local.get $b) (i32.const 57))))))
    (if (i32.eq (local.get $class) (i32.const 1))
      (then (return (i32.or (i32.and (i32.ge_u (local.get $b) (i32.const 97))
                                     (i32.le_u (local.get $b) (i32.const 122)))
                            (i32.and (i32.ge_u (local.get $b) (i32.const 65))
                                     (i32.le_u (local.get $b) (i32.const 90)))))))
    (if (i32.eq (local.get $class) (i32.const 3))
      (then (return (i32.or (i32.or (i32.eq (local.get $b) (i32.const 9))
                                    (i32.eq (local.get $b) (i32.const 10)))
                            (i32.or (i32.eq (local.get $b) (i32.const 13))
                                    (i32.eq (local.get $b) (i32.const 32)))))))
    (i32.or (i32.and (i32.ge_u (local.get $b) (i32.const 48))
                     (i32.le_u (local.get $b) (i32.const 57)))
            (i32.or (i32.and (i32.ge_u (local.get $b) (i32.const 97))
                             (i32.le_u (local.get $b) (i32.const 122)))
                    (i32.and (i32.ge_u (local.get $b) (i32.const 65))
                             (i32.le_u (local.get $b) (i32.const 90))))))"""


    # -- checked arithmetic ---------------------------------------------------
    #
    # `Int` is 64-bit two's complement and overflow *traps* (docs/arithmetic.md
    # — python bound-checks, rust uses checked_*, java *Exact, go revlAdd/…).
    # wasm has no checked arithmetic at all, so the test is written out and the
    # fault is `unreachable`, which is a wasm trap. The one thing this tier
    # cannot carry is the message: a wasm trap has no payload, so `revl: Int
    # overflow` is not attached to it the way the hosted tiers attach it.

    def _helper_int_add(self) -> str:
        # Signed overflow iff both operands differ in sign from the result.
        return """  (func $int_add (param $a i64) (param $b i64) (result i64)
    (local $r i64)
    (local.set $r (i64.add (local.get $a) (local.get $b)))
    (if (i64.lt_s
          (i64.and (i64.xor (local.get $a) (local.get $r))
                   (i64.xor (local.get $b) (local.get $r)))
          (i64.const 0))
      (then unreachable))
    (local.get $r))"""

    def _helper_int_sub(self) -> str:
        # Signed overflow iff the operands differ in sign and the result's sign
        # is not the minuend's.
        return """  (func $int_sub (param $a i64) (param $b i64) (result i64)
    (local $r i64)
    (local.set $r (i64.sub (local.get $a) (local.get $b)))
    (if (i64.lt_s
          (i64.and (i64.xor (local.get $a) (local.get $b))
                   (i64.xor (local.get $a) (local.get $r)))
          (i64.const 0))
      (then unreachable))
    (local.get $r))"""

    def _helper_int_mul(self) -> str:
        # Zero never overflows; otherwise the wrapped product must divide back
        # to the other operand exactly. The one case that does not reach the
        # comparison is `Int.MIN * -1`, where the division itself traps — which
        # is the same answer, since that product overflows too.
        return """  (func $int_mul (param $a i64) (param $b i64) (result i64)
    (local $r i64)
    (local.set $r (i64.mul (local.get $a) (local.get $b)))
    (if (i64.ne (local.get $a) (i64.const 0))
      (then
        (if (i64.ne (i64.div_s (local.get $r) (local.get $a)) (local.get $b))
          (then unreachable))))
    (local.get $r))"""

    def _helper_int32_narrow(self) -> str:
        # The checked Int -> Int32 narrowing, and the range gate the i32
        # arithmetic helpers below reuse. An i64 outside [-2^31, 2^31-1] traps
        # (`unreachable`) exactly as an Int32 add/sub/mul overflow does; a
        # wasm trap carries no payload, so `revl: Int32 overflow` is not
        # attached to it, the same limit the i64 helpers have.
        return """  (func $int32_narrow (param $v i64) (result i32)
    (if (i32.or
          (i64.lt_s (local.get $v) (i64.const -2147483648))
          (i64.gt_s (local.get $v) (i64.const 2147483647)))
      (then unreachable))
    (i32.wrap_i64 (local.get $v)))"""

    def _helper_int32_add(self) -> str:
        # Two i32s cannot overflow an i64 sum, so compute wide and re-impose the
        # 32-bit bound — the same shape go/ts use (docs/arithmetic.md).
        return """  (func $int32_add (param $a i32) (param $b i32) (result i32)
    (call $int32_narrow
      (i64.add (i64.extend_i32_s (local.get $a))
               (i64.extend_i32_s (local.get $b)))))"""

    def _helper_int32_sub(self) -> str:
        return """  (func $int32_sub (param $a i32) (param $b i32) (result i32)
    (call $int32_narrow
      (i64.sub (i64.extend_i32_s (local.get $a))
               (i64.extend_i32_s (local.get $b)))))"""

    def _helper_int32_mul(self) -> str:
        return """  (func $int32_mul (param $a i32) (param $b i32) (result i32)
    (call $int32_narrow
      (i64.mul (i64.extend_i32_s (local.get $a))
               (i64.extend_i32_s (local.get $b)))))"""

    def _helper_int_div_floor(self) -> str:
        # wasm i64.div_s truncates; step the quotient down when the operands
        # have opposite signs and the division was inexact.
        return """  (func $int_div_floor (param $a i64) (param $b i64) (result i64)
    (local $q i64)
    (local.set $q (i64.div_s (local.get $a) (local.get $b)))
    (if (result i64)
      (i32.and
        (i64.ne (i64.rem_s (local.get $a) (local.get $b)) (i64.const 0))
        (i32.ne (i64.lt_s (local.get $a) (i64.const 0))
                (i64.lt_s (local.get $b) (i64.const 0))))
      (then (i64.sub (local.get $q) (i64.const 1)))
      (else (local.get $q))))"""

    def _helper_int_div_euclid(self) -> str:
        # Never negate an operand. The old body was
        # `b > 0 ? div_floor(a, b) : -div_floor(a, -b)`, and `i64.sub` WRAPS —
        # so `-b` for b == Int.MIN stayed Int.MIN (the quotient against Int.MIN
        # came back negated) and the leading `-` for b == -1 turned the
        # trapping quotient 2^63 back into Int.MIN, silently. Truncate instead,
        # then step the quotient toward the divisor's sign when the truncated
        # remainder is negative: `i64.div_s` already traps on both Int.MIN / -1
        # and a zero divisor, which is exactly what the other tiers do.
        return """  (func $int_div_euclid (param $a i64) (param $b i64) (result i64)
    (local $q i64)
    (local.set $q (i64.div_s (local.get $a) (local.get $b)))
    (if (result i64)
      (i64.lt_s (i64.rem_s (local.get $a) (local.get $b)) (i64.const 0))
      (then
        (if (result i64) (i64.gt_s (local.get $b) (i64.const 0))
          (then (i64.sub (local.get $q) (i64.const 1)))
          (else (i64.add (local.get $q) (i64.const 1)))))
      (else (local.get $q))))"""

    def _helper_int_mod(self) -> str:
        # Euclidean remainder: always in [0, |b|), for either sign of b.
        return """  (func $int_mod (param $a i64) (param $b i64) (result i64)
    (local $ab i64)
    (local $m i64)
    (local.set $ab
      (if (result i64) (i64.lt_s (local.get $b) (i64.const 0))
        (then (i64.sub (i64.const 0) (local.get $b)))
        (else (local.get $b))))
    (local.set $m (i64.rem_s (local.get $a) (local.get $ab)))
    (if (result i64) (i64.lt_s (local.get $m) (i64.const 0))
      (then (i64.add (local.get $m) (local.get $ab)))
      (else (local.get $m))))"""

    def _helper_str_slice(self) -> str:
        # `$s` is a string address (i32); `$start`/`$end` are `Int` *values*
        # (i64) and are narrowed once, here, into the byte offsets they index.
        return """  (func $str_slice (param $s i32) (param $start i64) (param $end i64) (result i32)
    (local $from i32)
    (local $len i32)
    (local $p i32)
    (local.set $from (i32.wrap_i64 (local.get $start)))
    (local.set $len (i32.sub (i32.wrap_i64 (local.get $end)) (local.get $from)))
    (local.set $p (call $alloc_str (local.get $len)))
    (memory.copy
      (i32.add (local.get $p) (i32.const 4))
      (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $from))
      (local.get $len))
    (local.get $p))"""

    def _helper_str_char_at(self) -> str:
        return """  (func $str_char_at (param $s i32) (param $idx i64) (result i32)
    (local $p i32)
    (local.set $p (call $alloc_str (i32.const 1)))
    (i32.store8
      (i32.add (local.get $p) (i32.const 4))
      (i32.load8_u
        (i32.add (i32.add (local.get $s) (i32.const 4))
                 (i32.wrap_i64 (local.get $idx)))))
    (local.get $p))"""

    def _helper_str_char_code_at(self) -> str:
        # in: an address and an Int index. out: an Int (a code point), so the
        # byte that comes back has to be widened rather than returned as an i32.
        # This is the *Bytes* form (one byte per index); Str routes through
        # $str_cp_char_code_at, which decodes UTF-8 (docs/strings.md).
        return """  (func $str_char_code_at (param $s i32) (param $idx i64) (result i64)
    (i64.extend_i32_u
      (i32.load8_u
        (i32.add (i32.add (local.get $s) (i32.const 4))
                 (i32.wrap_i64 (local.get $idx))))))"""

    # -- Str as code points (docs/strings.md) --------------------------------
    #
    # A `Str` is a sequence of Unicode scalar values. In memory it is UTF-8
    # (a u32 byte-length prefix, then the bytes), so `length`/`charAt`/
    # `charCodeAt`/`slice` count and index in *code points*, walking UTF-8
    # continuation bytes rather than raw byte offsets. `Bytes` keeps the byte
    # helpers above. A code point boundary is any byte whose top two bits are
    # not `10` (i.e. `(b & 0xC0) != 0x80`).

    def _helper_str_cp_length(self) -> str:
        return """  (func $str_cp_length (param $s i32) (result i32)
    (local $len i32) (local $i i32) (local $count i32) (local $b i32)
    (local.set $len (i32.load (local.get $s)))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
        (local.set $b (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $i))))
        (if (i32.ne (i32.and (local.get $b) (i32.const 0xC0)) (i32.const 0x80))
          (then (local.set $count (i32.add (local.get $count) (i32.const 1)))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $loop)))
    (local.get $count))"""

    def _helper_str_cp_offset(self) -> str:
        # Byte offset of the `$cp`-th code point (or the byte length when `$cp`
        # is at/after the end), so a code-point index becomes a byte index.
        return """  (func $str_cp_offset (param $s i32) (param $cp i32) (result i32)
    (local $len i32) (local $i i32) (local $seen i32) (local $b i32)
    (local.set $len (i32.load (local.get $s)))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
        (br_if $done (i32.ge_s (local.get $seen) (local.get $cp)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (block $cont_done
          (loop $cont
            (br_if $cont_done (i32.ge_u (local.get $i) (local.get $len)))
            (local.set $b (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $i))))
            (br_if $cont_done (i32.ne (i32.and (local.get $b) (i32.const 0xC0)) (i32.const 0x80)))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $cont)))
        (local.set $seen (i32.add (local.get $seen) (i32.const 1)))
        (br $loop)))
    (local.get $i))"""

    def _helper_str_cp_offset_strict(self) -> str:
        # The same walk as `$str_cp_offset`, but it TRAPS instead of clamping.
        # `slice` needs the clamping form (a bound past the end is an empty
        # slice, never a fault) and character access needs this one: an index
        # outside `0 <= i < length()` has no character to read, so the other
        # five tiers fault there and this tier must too (docs/stdlib-2.0.md
        # §Str.codepoint_at). It matters more here than anywhere else, because
        # the clamping form answers the byte LENGTH for an index at or past the
        # end, and `$str_cp_char_code_at` then loaded from that offset — one
        # byte PAST the string's own bytes, which is the next allocation's
        # header. A negative index was worse than clamped: the walk's
        # `seen >= cp` guard is already true at `seen == 0`, so the offset came
        # back 0 and the read landed on the FIRST code point.
        return """  (func $str_cp_offset_strict (param $s i32) (param $cp i32) (result i32)
    (local $len i32) (local $i i32) (local $seen i32) (local $b i32)
    (if (i32.lt_s (local.get $cp) (i32.const 0)) (then (unreachable)))
    (local.set $len (i32.load (local.get $s)))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
        (br_if $done (i32.ge_s (local.get $seen) (local.get $cp)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (block $cont_done
          (loop $cont
            (br_if $cont_done (i32.ge_u (local.get $i) (local.get $len)))
            (local.set $b (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $i))))
            (br_if $cont_done (i32.ne (i32.and (local.get $b) (i32.const 0xC0)) (i32.const 0x80)))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $cont)))
        (local.set $seen (i32.add (local.get $seen) (i32.const 1)))
        (br $loop)))
    (if (i32.lt_s (local.get $seen) (local.get $cp)) (then (unreachable)))
    (if (i32.ge_u (local.get $i) (local.get $len)) (then (unreachable)))
    (local.get $i))"""

    def _helper_str_cp_slice(self) -> str:
        # `$start`/`$end` are code-point indices (Int values). JS slice
        # semantics: a NEGATIVE bound counts from the end, out-of-range bounds
        # clamp into [0, cp_length], and the slice is empty when the high bound
        # lands below the low one — never a trap (docs/stdlib-2.0.md §slice).
        # The end-relative step used to be missing: a negative bound clamped
        # straight to 0, so `"abcd".slice(-2, -1)` answered `""` on this tier
        # where every other answers `"c"`. `slice(-99, 4)` agreed by accident,
        # because clamping and counting from the end land on the same 0 there.
        return """  (func $str_cp_slice (param $s i32) (param $start i64) (param $end i64) (result i32)
    (local $cplen i32) (local $a i32) (local $b i32) (local $from i32) (local $to i32) (local $len i32) (local $p i32)
    (local.set $cplen (call $str_cp_length (local.get $s)))
    (local.set $a (i32.wrap_i64 (local.get $start)))
    (local.set $b (i32.wrap_i64 (local.get $end)))
    (if (i32.lt_s (local.get $a) (i32.const 0)) (then (local.set $a (i32.add (local.get $a) (local.get $cplen)))))
    (if (i32.lt_s (local.get $b) (i32.const 0)) (then (local.set $b (i32.add (local.get $b) (local.get $cplen)))))
    (if (i32.lt_s (local.get $b) (i32.const 0)) (then (local.set $b (i32.const 0))))
    (if (i32.lt_s (local.get $a) (i32.const 0)) (then (local.set $a (i32.const 0))))
    (if (i32.gt_s (local.get $a) (local.get $cplen)) (then (local.set $a (local.get $cplen))))
    (if (i32.lt_s (local.get $b) (local.get $a)) (then (local.set $b (local.get $a))))
    (if (i32.gt_s (local.get $b) (local.get $cplen)) (then (local.set $b (local.get $cplen))))
    (local.set $from (call $str_cp_offset (local.get $s) (local.get $a)))
    (local.set $to (call $str_cp_offset (local.get $s) (local.get $b)))
    (local.set $len (i32.sub (local.get $to) (local.get $from)))
    (local.set $p (call $alloc_str (local.get $len)))
    (memory.copy
      (i32.add (local.get $p) (i32.const 4))
      (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $from))
      (local.get $len))
    (local.get $p))"""

    def _helper_str_cp_char_at(self) -> str:
        # The whole scalar at code-point index `$idx`, as a new one-code-point
        # Str (its UTF-8 bytes copied out), not a single byte.
        return """  (func $str_cp_char_at (param $s i32) (param $idx i64) (result i32)
    (local $i i32) (local $from i32) (local $to i32) (local $len i32) (local $p i32)
    (local.set $i (i32.wrap_i64 (local.get $idx)))
    (local.set $from (call $str_cp_offset_strict (local.get $s) (local.get $i)))
    (local.set $to (call $str_cp_offset (local.get $s) (i32.add (local.get $i) (i32.const 1))))
    (local.set $len (i32.sub (local.get $to) (local.get $from)))
    (local.set $p (call $alloc_str (local.get $len)))
    (memory.copy
      (i32.add (local.get $p) (i32.const 4))
      (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $from))
      (local.get $len))
    (local.get $p))"""

    def _helper_str_cp_char_code_at(self) -> str:
        # The Unicode scalar value at code-point index `$idx`: a UTF-8 decode
        # (1–4 bytes) rather than a raw byte read, so an astral char returns
        # e.g. 128512, not the lead byte.
        return """  (func $str_cp_char_code_at (param $s i32) (param $idx i64) (result i64)
    (local $off i32) (local $base i32) (local $b0 i32)
    (local.set $off (call $str_cp_offset_strict (local.get $s) (i32.wrap_i64 (local.get $idx))))
    (local.set $base (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $off)))
    (local.set $b0 (i32.load8_u (local.get $base)))
    (i64.extend_i32_u
      (if (result i32) (i32.lt_u (local.get $b0) (i32.const 0x80))
        (then (local.get $b0))
        (else
          (if (result i32) (i32.lt_u (local.get $b0) (i32.const 0xE0))
            (then
              (i32.or
                (i32.shl (i32.and (local.get $b0) (i32.const 0x1F)) (i32.const 6))
                (i32.and (i32.load8_u (i32.add (local.get $base) (i32.const 1))) (i32.const 0x3F))))
            (else
              (if (result i32) (i32.lt_u (local.get $b0) (i32.const 0xF0))
                (then
                  (i32.or
                    (i32.or
                      (i32.shl (i32.and (local.get $b0) (i32.const 0x0F)) (i32.const 12))
                      (i32.shl (i32.and (i32.load8_u (i32.add (local.get $base) (i32.const 1))) (i32.const 0x3F)) (i32.const 6)))
                    (i32.and (i32.load8_u (i32.add (local.get $base) (i32.const 2))) (i32.const 0x3F))))
                (else
                  (i32.or
                    (i32.or
                      (i32.shl (i32.and (local.get $b0) (i32.const 0x07)) (i32.const 18))
                      (i32.shl (i32.and (i32.load8_u (i32.add (local.get $base) (i32.const 1))) (i32.const 0x3F)) (i32.const 12)))
                    (i32.or
                      (i32.shl (i32.and (i32.load8_u (i32.add (local.get $base) (i32.const 2))) (i32.const 0x3F)) (i32.const 6))
                      (i32.and (i32.load8_u (i32.add (local.get $base) (i32.const 3))) (i32.const 0x3F))))))))))))"""

    # -- lists: [u32 count][pad][slot0][slot1]… , one 8-byte slot per element --
    #
    # The count stays a u32 at offset 0 (the canonical-ABI shape a host reads);
    # the four bytes after it are padding, so the first element lands 8-aligned
    # and every element is at `8 + 8*i`. These helpers never learn the element
    # type — that is exactly why the slot width is uniform and why they move
    # elements as i64.

    def _helper_str_starts_with(self) -> str:
        # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith).
        # Both strings are canonical-ABI [u32 byte_len][bytes]; a code-point
        # prefix of a valid UTF-8 string is exactly a byte prefix, so a byte
        # comparison is the exact semantics. Empty prefix -> true.
        return """  (func $str_starts_with (param $s i32) (param $p i32) (result i32)
    (local $ls i32)
    (local $lp i32)
    (local $i i32)
    (local $ok i32)
    (local.set $ls (i32.load (local.get $s)))
    (local.set $lp (i32.load (local.get $p)))
    (if (i32.gt_u (local.get $lp) (local.get $ls))
      (then (return (i32.const 0))))
    (local.set $ok (i32.const 1))
    (block $done
      (loop $cmp
        (br_if $done (i32.ge_u (local.get $i) (local.get $lp)))
        (if (i32.ne
              (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $i)))
              (i32.load8_u (i32.add (i32.add (local.get $p) (i32.const 4)) (local.get $i))))
          (then (local.set $ok (i32.const 0)) (br $done)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $cmp)))
    (local.get $ok))"""

    def _helper_str_ends_with(self) -> str:
        return """  (func $str_ends_with (param $s i32) (param $p i32) (result i32)
    (local $ls i32)
    (local $lp i32)
    (local $i i32)
    (local $j i32)
    (local $ok i32)
    (local.set $ls (i32.load (local.get $s)))
    (local.set $lp (i32.load (local.get $p)))
    (if (i32.gt_u (local.get $lp) (local.get $ls))
      (then (return (i32.const 0))))
    (local.set $ok (i32.const 1))
    (local.set $i (i32.sub (local.get $ls) (local.get $lp)))
    (block $done
      (loop $cmp
        (br_if $done (i32.ge_u (local.get $i) (local.get $ls)))
        (local.set $j (i32.sub (local.get $i) (i32.sub (local.get $ls) (local.get $lp))))
        (if (i32.ne
              (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $i)))
              (i32.load8_u (i32.add (i32.add (local.get $p) (i32.const 4)) (local.get $j))))
          (then (local.set $ok (i32.const 0)) (br $done)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $cmp)))
    (local.get $ok))"""

    def _helper_str_to_int(self) -> str:
        # Str.to_int (FR-9, docs/stdlib-2.0.md §Str.to_int): total on the ASCII
        # digits with an optional leading `-`, Opt None (tag 0) otherwise. The
        # magnitude is accumulated as a wrapping i64 under unsigned guards:
        # each step rejects `n > (lim - d) / 10` (unsigned), where lim is
        # Int.MAX+1 for negatives (so `-9223372036854775808` — Int.MIN, whose
        # magnitude is 2^63 — is the ONE out-of-|MAX| magnitude that parses)
        # and Int.MAX for positives. The result is the tier's Opt[Int] tagged
        # cell: [u32 tag][pad][i64 payload], tag 1 = Some, 0 = None.
        return """  (func $str_to_int (param $s i32) (result i32)
    (local $len i32)
    (local $i i32)
    (local $neg i32)
    (local $b i32)
    (local $n i64)
    (local $d i64)
    (local $lim i64)
    (local $cell i32)
    (local.set $len (i32.load (local.get $s)))
    (local.set $i (i32.const 0))
    (local.set $neg (i32.const 0))
    (if (i32.and (i32.gt_u (local.get $len) (i32.const 0))
                 (i32.eq (i32.load8_u (i32.add (local.get $s) (i32.const 4))) (i32.const 45)))
      (then
        (local.set $neg (i32.const 1))
        (local.set $i (i32.const 1))))
    (local.set $n (i64.const 0))
    (local.set $lim (select
      (i64.const 0x8000000000000000)
      (i64.const 0x7fffffffffffffff)
      (local.get $neg)))
    (block $result
      (block $fail
        (if (i32.eq (local.get $i) (local.get $len))
          (then (br $fail)))
        (block $digits_done
          (loop $digits
            ;; normal exit: every byte consumed
            (br_if $digits_done (i32.ge_u (local.get $i) (local.get $len)))
            (local.set $b (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $i))))
            (if (i32.or (i32.lt_u (local.get $b) (i32.const 48))
                        (i32.gt_u (local.get $b) (i32.const 57)))
              (then (br $fail)))
            (local.set $d (i64.extend_i32_u (i32.sub (local.get $b) (i32.const 48))))
            (if (i64.gt_u (local.get $n)
                          (i64.div_u (i64.sub (local.get $lim) (local.get $d)) (i64.const 10)))
              (then (br $fail)))
            (local.set $n (i64.add (i64.mul (local.get $n) (i64.const 10)) (local.get $d)))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $digits)))
        ;; Some: tag 1, payload = -n (n may be 2^63, i.e. Int.MIN) or n
        (local.set $cell (call $alloc (i32.const 16)))
        (i32.store (local.get $cell) (i32.const 1))
        (if (local.get $neg)
          (then
            (if (i64.eq (local.get $n) (i64.const 0x8000000000000000))
              (then (i64.store (i32.add (local.get $cell) (i32.const 8)) (i64.const 0x8000000000000000)))
              (else (i64.store (i32.add (local.get $cell) (i32.const 8)) (i64.sub (i64.const 0) (local.get $n))))))
          (else (i64.store (i32.add (local.get $cell) (i32.const 8)) (local.get $n))))
        (br $result))
      ;; None: tag 0, zeroed payload
      (local.set $cell (call $alloc (i32.const 16)))
      (i32.store (local.get $cell) (i32.const 0))
      (i64.store (i32.add (local.get $cell) (i32.const 8)) (i64.const 0)))
    (local.get $cell))"""

    def _helper_list_slot(self) -> str:
        """The address of element `$i` of a list, or a trap.

        Named `$list_slot` rather than `$list_at`: `tests/test_458_logical_
        short_circuit.py` picks a function out of the module by substring, and
        a helper whose name contains `at` shadows the `fn at(...)` its index
        guard is written against.

        `xs[i]` used to be raw address arithmetic on `[count][pad][slot]…`, so
        an index at or past `count` read whatever slot-sized bytes followed the
        list in linear memory and handed them back as the element type. That is
        a value, not a fault: measured on `[1, 2, 3][7]` this tier answered `0`
        while python raised, go and rust panicked and java threw. The bound is
        compared UNSIGNED, so a negative index (`i64` sign bit set) is above
        every count and traps on the same edge — matching the negative-index
        fault the other tiers already have (#549).
        """
        return """  (func $list_slot (param $list i32) (param $i i64) (result i32)
    (if (i64.ge_u (local.get $i) (i64.extend_i32_u (i32.load (local.get $list))))
      (then unreachable))
    (i32.add (local.get $list)
      (i32.add (i32.const 8)
               (i32.mul (i32.wrap_i64 (local.get $i)) (i32.const 8)))))"""

    def _helper_list_push(self) -> str:
        return """  (func $list_push (param $list i32) (param $elem i64) (result i32)
    (local $n i32)
    (local $p i32)
    (local.set $n (i32.load (local.get $list)))
    (local.set $p
      (call $alloc
        (i32.add
          (i32.mul (i32.add (local.get $n) (i32.const 1)) (i32.const 8))
          (i32.const 8))))
    (i32.store (local.get $p) (i32.add (local.get $n) (i32.const 1)))
    (memory.copy
      (i32.add (local.get $p) (i32.const 8))
      (i32.add (local.get $list) (i32.const 8))
      (i32.mul (local.get $n) (i32.const 8)))
    (i64.store
      (i32.add
        (i32.add (local.get $p) (i32.const 8))
        (i32.mul (local.get $n) (i32.const 8)))
      (local.get $elem))
    (local.get $p))"""

    def _helper_list_concat(self) -> str:
        return """  (func $list_concat (param $a i32) (param $b i32) (result i32)
    (local $na i32)
    (local $nb i32)
    (local $p i32)
    (local.set $na (i32.load (local.get $a)))
    (local.set $nb (i32.load (local.get $b)))
    (local.set $p
      (call $alloc
        (i32.add
          (i32.mul (i32.add (local.get $na) (local.get $nb)) (i32.const 8))
          (i32.const 8))))
    (i32.store (local.get $p) (i32.add (local.get $na) (local.get $nb)))
    (memory.copy
      (i32.add (local.get $p) (i32.const 8))
      (i32.add (local.get $a) (i32.const 8))
      (i32.mul (local.get $na) (i32.const 8)))
    (memory.copy
      (i32.add
        (i32.add (local.get $p) (i32.const 8))
        (i32.mul (local.get $na) (i32.const 8)))
      (i32.add (local.get $b) (i32.const 8))
      (i32.mul (local.get $nb) (i32.const 8)))
    (local.get $p))"""

    def _helper_list_slice(self) -> str:
        # `$start`/`$end` are `Int` values; the element stride is bytes.
        #
        # The bounds are NORMALISED first, to the one reading every other tier
        # gives them (docs/stdlib-2.0.md §slice, issue #549): a negative bound
        # counts from the end, both clamp into [0, length], and the slice is
        # empty when the high bound lands below the low one. This helper used
        # the two Int values RAW, so `xs.slice(2, 99)` on a four-element list
        # computed a length of 97 and copied 776 bytes from beyond the list —
        # a wrong length with unrelated heap behind it, where py/ts/go/rust/
        # java all answer two elements — and `xs.slice(3, 1)` or a negative
        # bound made the length negative, which reached `$alloc` as a huge
        # unsigned size and trapped. The normalisation is the same one
        # `$str_cp_slice` performs, over element counts rather than code
        # points.
        return """  (func $list_slice (param $s i32) (param $start i64) (param $end i64) (result i32)
    (local $n i32)
    (local $from i32)
    (local $to i32)
    (local $len i32)
    (local $p i32)
    (local.set $n (i32.load (local.get $s)))
    (local.set $from (i32.wrap_i64 (local.get $start)))
    (local.set $to (i32.wrap_i64 (local.get $end)))
    (if (i32.lt_s (local.get $from) (i32.const 0))
      (then (local.set $from (i32.add (local.get $from) (local.get $n)))))
    (if (i32.lt_s (local.get $from) (i32.const 0))
      (then (local.set $from (i32.const 0))))
    (if (i32.gt_s (local.get $from) (local.get $n))
      (then (local.set $from (local.get $n))))
    (if (i32.lt_s (local.get $to) (i32.const 0))
      (then (local.set $to (i32.add (local.get $to) (local.get $n)))))
    (if (i32.lt_s (local.get $to) (i32.const 0))
      (then (local.set $to (i32.const 0))))
    (if (i32.gt_s (local.get $to) (local.get $n))
      (then (local.set $to (local.get $n))))
    (if (i32.lt_s (local.get $to) (local.get $from))
      (then (local.set $to (local.get $from))))
    (local.set $len (i32.sub (local.get $to) (local.get $from)))
    (local.set $p
      (call $alloc
        (i32.add (i32.mul (local.get $len) (i32.const 8)) (i32.const 8))))
    (i32.store (local.get $p) (local.get $len))
    (memory.copy
      (i32.add (local.get $p) (i32.const 8))
      (i32.add
        (i32.add (local.get $s) (i32.const 8))
        (i32.mul (local.get $from) (i32.const 8)))
      (i32.mul (local.get $len) (i32.const 8)))
    (local.get $p))"""

    # -- the reader builtins: split / join / indexOf (docs/stdlib-2.0.md) -----
    #
    # These three close the gap between "the Str boundary works" (concat-built
    # writers cross to wasm) and "the reader/parser artifacts cross too". Each
    # is expressed over the same linear-memory Str/List ABI as the helpers
    # above — a `Str` is `[u32 byte_len][utf8 bytes]`, a `List` is
    # `[u32 count][pad][i64 slot]…` with a `List[Str]` slot holding a str
    # address widened to i64. Their semantics mirror the reference tiers
    # (py/ts): index/count in *code points*, JS-shape split (trailing empties
    # kept, `""` → per-code-point pieces), and `List[Str].join(sep)`.

    def _helper_str_cmp(self) -> str:
        # Str ordering: -1/0/1 over the two byte strings. UTF-8 is built so that
        # comparing bytes as unsigned values orders strings by code point, which
        # is the order every other tier gives (docs/stdlib-2.0.md, #458 Str
        # ordering); a shorter string that is a prefix of the other sorts first.
        return """  (func $str_cmp (param $a i32) (param $b i32) (result i32)
    (local $na i32) (local $nb i32) (local $n i32) (local $i i32)
    (local $ca i32) (local $cb i32)
    (local.set $na (i32.load (local.get $a)))
    (local.set $nb (i32.load (local.get $b)))
    (local.set $n
      (select (local.get $na) (local.get $nb) (i32.lt_u (local.get $na) (local.get $nb))))
    (local.set $i (i32.const 0))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
        (local.set $ca
          (i32.load8_u (i32.add (i32.add (local.get $a) (i32.const 4)) (local.get $i))))
        (local.set $cb
          (i32.load8_u (i32.add (i32.add (local.get $b) (i32.const 4)) (local.get $i))))
        (if (i32.ne (local.get $ca) (local.get $cb))
          (then
            (return
              (select (i32.const -1) (i32.const 1)
                      (i32.lt_u (local.get $ca) (local.get $cb))))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $loop)))
    (if (i32.lt_u (local.get $na) (local.get $nb)) (then (return (i32.const -1))))
    (if (i32.gt_u (local.get $na) (local.get $nb)) (then (return (i32.const 1))))
    (i32.const 0))"""

    def _helper_list_index_of_str(self) -> str:
        # List[Str].indexOf(needle): the index of the first slot whose Str equals
        # the needle (`$str_eq`, byte equality), else -1. The i32 result is
        # sign-extended at the call site so -1 crosses to the tier's Int as -1.
        return """  (func $list_index_of_str (param $l i32) (param $x i32) (result i32)
    (local $n i32) (local $i i32)
    (local.set $n (i32.load (local.get $l)))
    (local.set $i (i32.const 0))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
        (if (call $str_eq
              (i32.wrap_i64
                (i64.load
                  (i32.add (local.get $l)
                    (i32.add (i32.const 8) (i32.mul (local.get $i) (i32.const 8))))))
              (local.get $x))
          (then (return (local.get $i))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $loop)))
    (i32.const -1))"""

    def _helper_list_index_of_slot(self) -> str:
        # List[Int|Int32|Bool].indexOf(needle): the slot holds the value's i64
        # pattern (Int as is, Int32/Bool zero-extended), so equality of the
        # element is equality of the slot and the needle in the same encoding.
        return """  (func $list_index_of_slot (param $l i32) (param $x i64) (result i32)
    (local $n i32) (local $i i32)
    (local.set $n (i32.load (local.get $l)))
    (local.set $i (i32.const 0))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
        (if (i64.eq
              (i64.load
                (i32.add (local.get $l)
                  (i32.add (i32.const 8) (i32.mul (local.get $i) (i32.const 8)))))
              (local.get $x))
          (then (return (local.get $i))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $loop)))
    (i32.const -1))"""

    def _helper_list_index_from_str(self) -> str:
        # List[Str].indexOf(needle, from) (issue #3512): `$list_index_of_str`
        # starting at slot `from`, clamped into [0, length].
        return """  (func $list_index_from_str (param $l i32) (param $x i32) (param $from i64) (result i32)
    (local $n i32) (local $i i32)
    (local.set $n (i32.load (local.get $l)))
    (local.set $i
      (if (result i32) (i64.lt_s (local.get $from) (i64.const 0))
        (then (i32.const 0))
        (else
          (if (result i32) (i64.gt_s (local.get $from) (i64.extend_i32_u (local.get $n)))
            (then (local.get $n))
            (else (i32.wrap_i64 (local.get $from)))))))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
        (if (call $str_eq
              (i32.wrap_i64
                (i64.load
                  (i32.add (local.get $l)
                    (i32.add (i32.const 8) (i32.mul (local.get $i) (i32.const 8))))))
              (local.get $x))
          (then (return (local.get $i))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $loop)))
    (i32.const -1))"""

    def _helper_list_index_from_slot(self) -> str:
        # List[Int|Int32|Bool].indexOf(needle, from) (issue #3512):
        # `$list_index_of_slot` starting at slot `from`, clamped into
        # [0, length].
        return """  (func $list_index_from_slot (param $l i32) (param $x i64) (param $from i64) (result i32)
    (local $n i32) (local $i i32)
    (local.set $n (i32.load (local.get $l)))
    (local.set $i
      (if (result i32) (i64.lt_s (local.get $from) (i64.const 0))
        (then (i32.const 0))
        (else
          (if (result i32) (i64.gt_s (local.get $from) (i64.extend_i32_u (local.get $n)))
            (then (local.get $n))
            (else (i32.wrap_i64 (local.get $from)))))))
    (block $done
      (loop $loop
        (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
        (if (i64.eq
              (i64.load
                (i32.add (local.get $l)
                  (i32.add (i32.const 8) (i32.mul (local.get $i) (i32.const 8)))))
              (local.get $x))
          (then (return (local.get $i))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $loop)))
    (i32.const -1))"""

    def _helper_str_index_from(self) -> str:
        # Str.indexOf(needle, from) (issue #3512): `from` is a code-point
        # index clamped into [0, length] by the walk (a negative one never
        # enters it, a large one stops at the end). The walk moves `from` code
        # points to a byte offset, then the same byte scan as `$str_index_of`
        # runs from there and the code points skipped are added back. An
        # empty needle answers the clamped index. The i32 result is
        # sign-extended by the call site.
        return """  (func $str_index_from (param $s i32) (param $needle i32) (param $from i64) (result i32)
    (local $ls i32) (local $ln i32) (local $i i32) (local $j i32) (local $ok i32)
    (local $cp i32) (local $b i32) (local $start i32)
    (local.set $ls (i32.load (local.get $s)))
    (local.set $ln (i32.load (local.get $needle)))
    (local.set $i (i32.const 0))
    (local.set $cp (i32.const 0))
    (block $advdone
      (loop $adv
        (br_if $advdone (i32.ge_u (local.get $i) (local.get $ls)))
        (br_if $advdone (i64.ge_s (i64.extend_i32_u (local.get $cp)) (local.get $from)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (block $skipdone
          (loop $skip
            (br_if $skipdone (i32.ge_u (local.get $i) (local.get $ls)))
            (local.set $b (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $i))))
            (br_if $skipdone (i32.ne (i32.and (local.get $b) (i32.const 0xC0)) (i32.const 0x80)))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $skip)))
        (local.set $cp (i32.add (local.get $cp) (i32.const 1)))
        (br $adv)))
    (if (i32.eqz (local.get $ln)) (then (return (local.get $cp))))
    (local.set $start (local.get $i))
    (block $notfound
      (loop $scan
        (br_if $notfound
          (i32.gt_u (i32.add (local.get $i) (local.get $ln)) (local.get $ls)))
        (local.set $ok (i32.const 1))
        (local.set $j (i32.const 0))
        (block $cmpdone
          (loop $cmp
            (br_if $cmpdone (i32.ge_u (local.get $j) (local.get $ln)))
            (if (i32.ne
                  (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4))
                                        (i32.add (local.get $i) (local.get $j))))
                  (i32.load8_u (i32.add (i32.add (local.get $needle) (i32.const 4)) (local.get $j))))
              (then (local.set $ok (i32.const 0)) (br $cmpdone)))
            (local.set $j (i32.add (local.get $j) (i32.const 1)))
            (br $cmp)))
        (if (local.get $ok)
          (then
            (local.set $j (local.get $start))
            (block $cpdone
              (loop $cploop
                (br_if $cpdone (i32.ge_u (local.get $j) (local.get $i)))
                (local.set $b (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $j))))
                (if (i32.ne (i32.and (local.get $b) (i32.const 0xC0)) (i32.const 0x80))
                  (then (local.set $cp (i32.add (local.get $cp) (i32.const 1)))))
                (local.set $j (i32.add (local.get $j) (i32.const 1)))
                (br $cploop)))
            (return (local.get $cp))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $scan)))
    (i32.const -1))"""

    def _helper_str_index_of(self) -> str:
        # Str.indexOf(needle): a byte substring scan; on a hit, the byte offset
        # is converted to the *code-point* index (the reference tiers return a
        # code-point index — py `str.find`, ts `Array.from(x.slice(0,at)).length`).
        # Empty needle → 0 (matches "".find("")/indexOf("")); absent → -1. The
        # result is an i32 that the call site sign-extends to the tier's Int.
        return """  (func $str_index_of (param $s i32) (param $needle i32) (result i32)
    (local $ls i32) (local $ln i32) (local $i i32) (local $j i32) (local $ok i32)
    (local $cp i32) (local $b i32)
    (local.set $ls (i32.load (local.get $s)))
    (local.set $ln (i32.load (local.get $needle)))
    (if (i32.eqz (local.get $ln)) (then (return (i32.const 0))))
    (local.set $i (i32.const 0))
    (block $notfound
      (loop $scan
        (br_if $notfound
          (i32.gt_u (i32.add (local.get $i) (local.get $ln)) (local.get $ls)))
        (local.set $ok (i32.const 1))
        (local.set $j (i32.const 0))
        (block $cmpdone
          (loop $cmp
            (br_if $cmpdone (i32.ge_u (local.get $j) (local.get $ln)))
            (if (i32.ne
                  (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4))
                                        (i32.add (local.get $i) (local.get $j))))
                  (i32.load8_u (i32.add (i32.add (local.get $needle) (i32.const 4)) (local.get $j))))
              (then (local.set $ok (i32.const 0)) (br $cmpdone)))
            (local.set $j (i32.add (local.get $j) (i32.const 1)))
            (br $cmp)))
        (if (local.get $ok)
          (then
            (local.set $cp (i32.const 0))
            (local.set $j (i32.const 0))
            (block $cpdone
              (loop $cploop
                (br_if $cpdone (i32.ge_u (local.get $j) (local.get $i)))
                (local.set $b (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $j))))
                (if (i32.ne (i32.and (local.get $b) (i32.const 0xC0)) (i32.const 0x80))
                  (then (local.set $cp (i32.add (local.get $cp) (i32.const 1)))))
                (local.set $j (i32.add (local.get $j) (i32.const 1)))
                (br $cploop)))
            (return (local.get $cp))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $scan)))
    (i32.const -1))"""

    def _helper_str_split(self) -> str:
        # Str.split(sep) → List[Str]. JS-shape (docs/stdlib-2.0.md §split):
        # trailing empties are kept ("a,".split(",") → ["a",""]) and the
        # empty-string result is one empty piece (""→[""]). An empty separator
        # splits into per-code-point pieces (py `list(v)`), so ""→[] there.
        # Each piece is a freshly allocated Str; pieces are appended through
        # `$list_push`, so the result is a standard `[count][pad][slot]…` list
        # of str addresses.
        return """  (func $str_split (param $s i32) (param $sep i32) (result i32)
    (local $ls i32) (local $lsep i32) (local $list i32) (local $start i32)
    (local $i i32) (local $j i32) (local $ok i32) (local $seg i32) (local $seglen i32) (local $b i32)
    (local.set $ls (i32.load (local.get $s)))
    (local.set $lsep (i32.load (local.get $sep)))
    (local.set $list (call $alloc (i32.const 8)))
    (i32.store (local.get $list) (i32.const 0))
    (if (i32.eqz (local.get $lsep))
      (then
        (local.set $i (i32.const 0))
        (block $cpdone
          (loop $cploop
            (br_if $cpdone (i32.ge_u (local.get $i) (local.get $ls)))
            (local.set $j (i32.add (local.get $i) (i32.const 1)))
            (block $skipdone
              (loop $skip
                (br_if $skipdone (i32.ge_u (local.get $j) (local.get $ls)))
                (local.set $b (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $j))))
                (br_if $skipdone (i32.ne (i32.and (local.get $b) (i32.const 0xC0)) (i32.const 0x80)))
                (local.set $j (i32.add (local.get $j) (i32.const 1)))
                (br $skip)))
            (local.set $seglen (i32.sub (local.get $j) (local.get $i)))
            (local.set $seg (call $alloc_str (local.get $seglen)))
            (memory.copy (i32.add (local.get $seg) (i32.const 4))
                         (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $i))
                         (local.get $seglen))
            (local.set $list (call $list_push (local.get $list) (i64.extend_i32_u (local.get $seg))))
            (local.set $i (local.get $j))
            (br $cploop)))
        (return (local.get $list))))
    (local.set $start (i32.const 0))
    (local.set $i (i32.const 0))
    (block $done
      (loop $scan
        (br_if $done (i32.gt_u (i32.add (local.get $i) (local.get $lsep)) (local.get $ls)))
        (local.set $ok (i32.const 1))
        (local.set $j (i32.const 0))
        (block $cmpdone
          (loop $cmp
            (br_if $cmpdone (i32.ge_u (local.get $j) (local.get $lsep)))
            (if (i32.ne
                  (i32.load8_u (i32.add (i32.add (local.get $s) (i32.const 4))
                                        (i32.add (local.get $i) (local.get $j))))
                  (i32.load8_u (i32.add (i32.add (local.get $sep) (i32.const 4)) (local.get $j))))
              (then (local.set $ok (i32.const 0)) (br $cmpdone)))
            (local.set $j (i32.add (local.get $j) (i32.const 1)))
            (br $cmp)))
        (if (local.get $ok)
          (then
            (local.set $seglen (i32.sub (local.get $i) (local.get $start)))
            (local.set $seg (call $alloc_str (local.get $seglen)))
            (memory.copy (i32.add (local.get $seg) (i32.const 4))
                         (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $start))
                         (local.get $seglen))
            (local.set $list (call $list_push (local.get $list) (i64.extend_i32_u (local.get $seg))))
            (local.set $i (i32.add (local.get $i) (local.get $lsep)))
            (local.set $start (local.get $i))
            (br $scan)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $scan)))
    (local.set $seglen (i32.sub (local.get $ls) (local.get $start)))
    (local.set $seg (call $alloc_str (local.get $seglen)))
    (memory.copy (i32.add (local.get $seg) (i32.const 4))
                 (i32.add (i32.add (local.get $s) (i32.const 4)) (local.get $start))
                 (local.get $seglen))
    (local.set $list (call $list_push (local.get $list) (i64.extend_i32_u (local.get $seg))))
    (local.get $list))"""

    def _helper_str_join(self) -> str:
        # List[Str].join(sep) → Str (receiver is the list, argument the
        # separator — the TS orientation the tier follows). Two passes: sum the
        # element byte lengths plus (n-1) separators, allocate the result once,
        # then copy each element with a separator before all but the first.
        # An empty list joins to "" (docs/stdlib-2.0.md §join).
        return """  (func $str_join (param $list i32) (param $sep i32) (result i32)
    (local $n i32) (local $lsep i32) (local $i i32) (local $total i32)
    (local $elem i32) (local $elen i32) (local $out i32) (local $cur i32)
    (local.set $n (i32.load (local.get $list)))
    (local.set $lsep (i32.load (local.get $sep)))
    (if (i32.eqz (local.get $n))
      (then (return (call $alloc_str (i32.const 0)))))
    (local.set $total (i32.mul (i32.sub (local.get $n) (i32.const 1)) (local.get $lsep)))
    (local.set $i (i32.const 0))
    (block $sumdone
      (loop $sum
        (br_if $sumdone (i32.ge_u (local.get $i) (local.get $n)))
        (local.set $elem (i32.wrap_i64
          (i64.load (i32.add (i32.add (local.get $list) (i32.const 8))
                             (i32.mul (local.get $i) (i32.const 8))))))
        (local.set $total (i32.add (local.get $total) (i32.load (local.get $elem))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $sum)))
    (local.set $out (call $alloc_str (local.get $total)))
    (local.set $cur (i32.add (local.get $out) (i32.const 4)))
    (local.set $i (i32.const 0))
    (block $wdone
      (loop $write
        (br_if $wdone (i32.ge_u (local.get $i) (local.get $n)))
        (if (i32.gt_u (local.get $i) (i32.const 0))
          (then
            (memory.copy (local.get $cur) (i32.add (local.get $sep) (i32.const 4)) (local.get $lsep))
            (local.set $cur (i32.add (local.get $cur) (local.get $lsep)))))
        (local.set $elem (i32.wrap_i64
          (i64.load (i32.add (i32.add (local.get $list) (i32.const 8))
                             (i32.mul (local.get $i) (i32.const 8))))))
        (local.set $elen (i32.load (local.get $elem)))
        (memory.copy (local.get $cur) (i32.add (local.get $elem) (i32.const 4)) (local.get $elen))
        (local.set $cur (i32.add (local.get $cur) (local.get $elen)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $write)))
    (local.get $out))"""



    # -- type inference -------------------------------------------------------

    def _infer_type(self, node: Any, scope: _Scope, expected: str | None = None) -> str | None:
        if not isinstance(node, dict) or "kind" not in node:
            raise EmitError("malformed v3 expression")
        if node.get("widen") == "Int":
            return "Int"  # Int32 widened to Int (docs/arithmetic.md)
        if node.get("widen") == "Float":
            return "Float"  # Int/Int32 widened to binary64 (docs/arithmetic.md)
        kind = node["kind"]
        if kind == "lit":
            value = node.get("value")
            if isinstance(value, bool):
                return "Bool"
            if isinstance(value, int) and not isinstance(value, bool):
                return "Int"
            if isinstance(value, str):
                return "Str"
            if isinstance(value, float):
                return "Float"
            raise EmitError(f"literal {value!r} is not lowerable on this tier")
        if kind == "var":
            name = node.get("name")
            if name == "None":  # built-in Opt None
                if expected and self._tagged_layout(expected) is not None:
                    return expected
                return "Opt[Int]"
            _ident(name, "name")
            if name not in scope.types:
                raise EmitError(f"unbound name {name!r}")
            return scope.types[name]
        if kind == "__wat":
            # a component-path expression already lowered to WAT (a `req` call,
            # config/host access); it is opaque here but carries its type
            return node.get("ty")
        if kind == "bin":
            op = node.get("op")
            if op == "??":
                return self._nullish_type(node, scope)
            left = self._infer_type(node.get("left"), scope)
            right = self._infer_type(node.get("right"), scope)
            if op in ("==", "===", "!=", "!==", "<", ">", "<=", ">=", "&&", "||"):
                return "Bool"
            if op == "+" and left == "Str" and right == "Str":
                return "Str"
            if op == "+" and _is_list_type(left) and left == right:
                return left
            if op == "/":
                # `/` is TRUE division and yields Float even over two Ints
                # (docs/arithmetic.md).
                return "Float"
            if op in ("+", "-", "*", "%") and (
                    node.get("operands") == "Float"
                    or left == "Float" or right == "Float"):
                return "Float"
            if op in ("&", "|", "^", "<<", ">>"):
                return "Int32"  # bitwise ops are Int32-only (docs/arithmetic.md)
            if node.get("operands") == "Int32":
                return "Int32"  # Int32 arithmetic stays Int32 (docs/arithmetic.md)
            return "Int"
        if kind == "un":
            op = node.get("op")
            if op == "!":
                return "Bool"
            if op == "~":
                return "Int32"  # bitwise complement is Int32-only (docs/arithmetic.md)
            if op == "-":
                operand_ty = self._infer_type(node.get("operand"), scope)
                if operand_ty == "Float" or node.get("operands") == "Float":
                    return "Float"
                return "Int32" if node.get("operands") == "Int32" else "Int"
            raise EmitError(f"unsupported unary operator {op!r}")
        if kind == "call":
            return self._call_type(node, scope)
        if kind == "builtin":
            return self._builtin_type(node, scope)
        if kind == "field":
            target_ty = self._infer_type(node.get("target"), scope)
            fields = self._record_fields(target_ty)
            if fields is None:
                raise EmitError(f"field access on non-record type {target_ty!r}")
            name = _ident(node.get("name"), "field name")
            if name not in fields:
                raise EmitError(f"record {target_ty!r} has no field {name!r}")
            return fields[name]
        if kind == "index":
            target_ty = self._infer_type(node.get("target"), scope)
            if target_ty == "Str":
                return "Str"
            if _is_list_type(target_ty):
                return _list_elem(target_ty)
            raise EmitError(f"indexing is only lowerable for Str and List, got {target_ty!r}")
        if kind == "len":
            return "Int"
        if kind == "if":
            then_ty = self._infer_type(node.get("then"), scope, expected)
            else_ty = self._infer_type(node.get("else"), scope, expected)
            if then_ty != else_ty:
                raise EmitError("if branches must have the same type on this tier")
            return then_ty
        if kind == "record":
            return self._record_type(node, scope, expected)
        if kind == "record_update":
            return self._infer_type(node.get("base"), scope, expected)
        if kind == "list":
            return self._list_type(node, scope, expected)
        if kind == "interp":
            return "Str"
        if kind == "adt":
            case = node.get("case")
            if expected and self._tagged_layout(expected) is not None \
                    and any(c == case for c, _ in self._tagged_layout(expected)):
                return expected
            return node.get("type")
        if kind == "match":
            # The arm body may reference the arm's payload binding, so infer it
            # in a scope that *knows* that binding's type — exactly as
            # `_match_expr.arm_scope` does when lowering. Without this, a match
            # with a payload bind used as an operand (`s + match x { J(v) => v,
            # … }`, common inside a loop) raised "unbound name" during type
            # inference even though it lowers fine.
            layout = self._tagged_layout(self._infer_type(node.get("scrutinee"), scope))
            for arm in node.get("arms") or []:
                arm_scope = scope
                bind = arm.get("bind")
                if bind:
                    payload_ty = arm.get("payload_type")
                    if payload_ty in (None, "Any") and layout is not None:
                        payload_ty = next(
                            (p for c, p in layout if c == arm.get("pattern")), None)
                    if payload_ty == "Any":
                        payload_ty = None
                    arm_scope = _Scope(dict(scope.slots), dict(scope.types))
                    arm_scope.types[bind] = payload_ty or "Int"
                return self._infer_type(arm.get("body"), arm_scope, expected)
            return expected
        if kind == "arrow":
            raise EmitError("arrow values are not lowerable on this tier — the wasm module has no closures")
        if kind == "maplit":
            raise EmitError(
                "the Map value type is not lowerable on this tier yet — "
                "no representation here; use a hosted backend")
        if kind in ("optfield", "optcall"):
            raise EmitError(
                f"optional chaining (`?.`) is not yet lowerable on the wasm tier "
                f"({kind!r}) — unwrap with `match` or `??` for now")
        raise EmitError(f"unsupported v3 expression kind {kind!r}")

    def _arrow_callee(self, callee: dict):
        """The arrow node being called, if this callee is an arrow value:
        a local `let f = x => …` (inlined) or an inline `(x => …)(…)`."""
        if callee.get("kind") == "arrow":
            return callee
        if callee.get("kind") == "var":
            return self._arrows.get(callee.get("name"))
        return None

    def _call_type(self, node: dict, scope: _Scope) -> str | None:
        callee = node.get("callee") or {}
        arrow = self._arrow_callee(callee)
        if arrow is not None:
            inner = _Scope(dict(scope.slots), dict(scope.types))
            for p, a in zip(arrow.get("params") or [], node.get("args") or []):
                inner.types[p] = self._infer_type(a, scope)
            return self._infer_type(arrow.get("body"), inner)
        if callee.get("kind") != "var":
            raise EmitError("only direct function calls are lowerable on this tier")
        name = _ident(callee.get("name"), "callee")
        if name == "Some":  # built-in Opt Some(x)
            args = node.get("args") or []
            inner = self._infer_type(args[0], scope) if args else "Int"
            return f"Opt[{inner or 'Int'}]"
        # the same table `_call_expr` lowers the call through (issue #1600): a
        # `@wasm`-bodied extern is a callable, so asking for its type first
        # (an index, a `let`, a method receiver) must not call it unknown.
        sig = self.fn_sigs.get(name) or self.extern_sigs.get(name)
        if sig is None:
            self._refuse_bodyless_extern(name, "")
            raise EmitError(f"callee {name!r} is not a lowerable function")
        return sig["returns"]


    def _builtin_type(self, node: dict, scope: _Scope) -> str | None:
        method = node.get("method")
        target_ty = self._infer_type(node.get("target"), scope)
        if method == "length":
            return "Int"
        # Int/Int32 width conversions (docs/arithmetic.md). The Str form
        # (parse) is handled below.
        if method == "to_int" and target_ty == "Int32":
            return "Int"
        if method == "to_int32":
            return "Int32"
        if method in ("div_trunc", "div_floor", "div_euclid", "mod"):
            return "Int"
        # The specified Float math surface (docs/arithmetic.md, "Float math").
        if method in _WASM_FLOAT_MATH:
            if target_ty != "Float":
                raise EmitError(f"{method} is only lowerable on Float values")
            return "Float"
        if method in ("floor_to_int", "trunc_to_int", "round_to_int"):
            if target_ty != "Float":
                raise EmitError(f"{method} is only lowerable on Float values")
            return "Int"
        if method == "to_float":
            if target_ty != "Int":
                raise EmitError("to_float is only lowerable on Int values")
            return "Float"
        if method == "push":
            if not _is_list_type(target_ty):
                raise EmitError("push is only lowerable on List values")
            return target_ty
        if method == "concat":
            if target_ty not in ("Str", "Bytes") and not _is_list_type(target_ty):
                raise EmitError("concat is only lowerable on Str/Bytes/List values")
            return target_ty
        if method == "slice":
            if target_ty not in ("Str", "Bytes") and not _is_list_type(target_ty):
                raise EmitError("slice is only lowerable on Str/Bytes/List values")
            return target_ty
        if method == "charAt":
            if target_ty not in ("Str", "Bytes"):
                raise EmitError("charAt is only lowerable on Str/Bytes values")
            return "Str"
        if method == "charCodeAt":
            if target_ty not in ("Str", "Bytes"):
                raise EmitError("charCodeAt is only lowerable on Str/Bytes values")
            return "Int"
        # Codepoint-at-index scan (item 276, docs/stdlib-2.0.md §Str.codepoint_at).
        if method == "codepoint_at":
            if target_ty not in ("Str", "Bytes"):
                raise EmitError("codepoint_at is only lowerable on Str/Bytes values")
            return "Int"
        if method == "to_str":
            if target_ty not in ("Int", "Float"):
                raise EmitError("to_str is only lowerable on Int/Float values")
            return "Str"
        # The reverse of `codepoint_at` (issue #2285, docs/stdlib-2.0.md
        # §Int.to_char).
        if method == "to_char":
            if target_ty != "Int":
                raise EmitError("to_char is only lowerable on Int values")
            return "Str"
        # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith).
        if method == "startsWith" or method == "endsWith":
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(
                    f"{method} is only lowerable on Str/Bytes values")
            return "Bool"
        # Str.to_int (FR-9): the Int32 widen above returns Int; the parse form
        # answers the tier's Opt[Int] tagged cell.
        if method == "to_int" and target_ty == "Str":
            return "Opt[Int]"
        if method == "indexOf":
            # The reader's search probe. Lowered over the linear-memory Str ABI
            # (a byte scan, code-point index out); List.indexOf needs a
            # per-element comparison the harness never reaches, so it stays a
            # named refusal.
            if target_ty in ("Str", "Bytes"):
                return "Int"
            if _is_list_type(target_ty) and _list_elem(target_ty) in _INDEX_OF_ELEMS:
                return "Int"
            raise EmitError(
                "indexOf is not lowerable on this tier yet for List — the "
                "element comparison has no representation here for "
                f"{target_ty!r} (only List[Str]/List[Int]/List[Int32]/"
                "List[Bool] have one); use a hosted backend")
        if method == "split":
            # Str.split(sep) → List[Str] (docs/stdlib-2.0.md §split).
            if target_ty not in ("Str", "Bytes"):
                raise EmitError("split is only lowerable on Str values")
            return "List[Str]"
        if method == "join":
            # List[Str].join(sep) → Str; the receiver must be a List[Str].
            if not _is_list_type(target_ty) or _list_elem(target_ty) != "Str":
                raise EmitError("join is only lowerable on List[Str] values")
            return "Str"
        if method in ("set", "lookup", "has", "size", "keys", "remove"):
            raise EmitError(
                f"`{method}` is not lowerable on this tier yet — the Map value "
                f"type has no representation here; use a hosted backend")
        # Single-character ASCII classifiers (item 233): Bool on Str/Bytes.
        if method in ("is_digit", "is_alpha", "is_alnum", "is_space"):
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(
                    f"{method} is only lowerable on Str/Bytes values")
            return "Bool"
        if method in ("text", "bytes"):
            raise EmitError(_utf8_pair_refusal(method))
        raise EmitError(f"unsupported builtin method {method!r}")

    def _record_type(self, node: dict, scope: _Scope, expected: str | None) -> str:
        fields: list[tuple[str, str]] = []
        # Where the literal flows into a record type (a return, a typed local,
        # a field of an outer record), that type's own field types are the
        # `expected` of each value, so `{ ok: false, params: [] }` pins its
        # empty list to the declared `List[Str]` exactly as `_record_expr` does
        # when it lowers the field.
        declared = self._record_fields(expected) if expected is not None else None
        for raw_name, raw_value in node.get("fields") or []:
            name = _ident(raw_name, "record field")
            ftype = self._infer_type(raw_value, scope, (declared or {}).get(name))
            if ftype is None or ftype == "Unit":
                raise EmitError(f"record field {name!r} has void type")
            fields.append((name, ftype))
        if expected is not None and self._record_fields(expected) is not None:
            return expected
        field_names = {name for name, _ in fields}
        for name, spec in self.all_types.items():
            if spec.get("kind") == "record" and set(spec.get("fields") or {}) == field_names:
                return name
        return self._anon_record(fields)

    def _list_type(self, node: dict, scope: _Scope, expected: str | None) -> str:
        if expected is not None and _is_list_type(expected):
            return expected
        # An annotated `let`/`var x: List[T] = []` threads the declared type onto
        # the literal as `expected` (roadmap 107) — the author's own annotation,
        # and the only type an empty positional literal can carry. Same pin the
        # empty-Map case uses; read it when no surface type flowed in.
        if expected is None:
            pinned = node.get("expected")
            if _is_list_type(pinned):
                return pinned
            # An unannotated `let xs = []` typed from how its block uses it
            # (`_flow_empty_list`), kept off the shared IR node.
            flowed = self._flowed_lists.get(id(node))
            if flowed is not None:
                return flowed
        items = node.get("items") or []
        if not items:
            raise EmitError("an untyped empty list literal needs an expected List type")
        elem_ty = self._infer_type(items[0], scope)
        if elem_ty is None or elem_ty == "Unit":
            raise EmitError("list elements cannot be void")
        for item in items[1:]:
            if self._infer_type(item, scope) != elem_ty:
                raise EmitError("all list elements must have the same type on this tier")
        return f"List[{elem_ty}]"

    # -- expression lowering --------------------------------------------------

    def _expr(self, node: Any, scope: _Scope, where: str, expected: str | None = None) -> _E:
        if not isinstance(node, dict) or "kind" not in node:
            raise EmitError(f"{where}: malformed v3 expression {node!r}")
        # Widening sites (docs/arithmetic.md): the frontend marks every
        # implicit numeric conversion so each backend emits it at the same
        # place. Int32 -> Int is a sign-extend; Int/Int32 -> Float is the
        # binary64 conversion every tier performs (Int / Int is Float).
        if node.get("widen") == "Int":
            inner = {k: v for k, v in node.items() if k != "widen"}
            operand = self._expr(inner, scope, where, "Int32")
            return _E(f"(i64.extend_i32_s {operand.wat})", "Int")
        if node.get("widen") == "Float":
            inner = {k: v for k, v in node.items() if k != "widen"}
            value = self._expr(inner, scope, where)
            if value.ty == "Float":
                return value
            if value.ty == "Int":
                return _E(f"(f64.convert_i64_s {value.wat})", "Float")
            if value.ty == "Int32":
                return _E(f"(f64.convert_i32_s {value.wat})", "Float")
            raise EmitError(
                f"{where}: only Int/Int32 values widen to Float, got {value.ty!r}")
        kind = node["kind"]
        if kind == "__wat":
            return _E(node.get("wat"), node.get("ty"))
        if kind == "lit":
            value = node.get("value")
            if isinstance(value, bool):
                return _E("(i32.const 1)" if value else "(i32.const 0)", "Bool")
            if isinstance(value, int) and not isinstance(value, bool):
                # an Int literal is a 64-bit *value*; only offsets and counts
                # stay i32.const
                return _E(f"(i64.const {value})", "Int")
            if isinstance(value, str):
                return _E(self._str_ptr(value), "Str")
            if isinstance(value, float):
                # Float is a native f64 value (locals, fields, list elements,
                # return values and the boundary all use it); a slot stores its
                # bit pattern, see `_slot_value`.
                return _E(f"(f64.const {_f64_literal(value)})", "Float")
            raise EmitError(f"{where}: literal {value!r} is not lowerable on this tier")
        if kind == "var":
            name = node.get("name")
            if name == "None":  # built-in Opt None
                ty = expected if self._tagged_layout(expected) is not None else "Opt[Int]"
                return self._make_tagged(ty, "None", None, scope, where)
            _ident(name, f"{where}: name")
            if name not in scope.slots:
                raise EmitError(f"{where}: unbound name {name!r}")
            return _E(scope.slots[name], scope.types[name])
        if kind == "bin":
            return self._bin_expr(node, scope, where)
        if kind == "un":
            return self._un_expr(node, scope, where)
        if kind == "call":
            return self._call_expr(node, scope, where, expected)
        if kind == "builtin":
            return self._builtin_expr(node, scope, where, expected)
        if kind == "field":
            return self._field_expr(node, scope, where)
        if kind == "index":
            return self._index_expr(node, scope, where)
        if kind == "len":
            return self._len_expr(node, scope, where)
        if kind == "if":
            return self._if_expr(node, scope, where, expected)
        if kind == "record":
            return self._record_expr(node, scope, where, expected)
        if kind == "record_update":
            return self._record_update_expr(node, scope, where, expected)
        if kind == "list":
            return self._list_expr(node, scope, where, expected)
        if kind == "interp":
            return self._interp_expr(node, scope, where)
        if kind == "adt":
            return self._adt_expr(node, scope, where, expected)
        if kind == "match":
            return self._match_expr(node, scope, where, expected)
        if kind == "arrow":
            raise EmitError(f"{where}: arrow values are not lowerable on this tier")
        if kind == "maplit":
            raise EmitError(
                f"{where}: the Map value type is not lowerable on this tier yet — "
                f"no representation here; use a hosted backend")
        if kind in ("optfield", "optcall"):
            raise EmitError(
                f"{where}: optional chaining (`?.`) is not yet lowerable on the "
                f"wasm tier ({kind!r}) — unwrap with `match` or `??` for now")
        raise EmitError(f"{where}: unsupported v3 expression kind {kind!r}")

    def _opt_payload(self, ty: str | None) -> str | None:
        """The `Some` payload type of an `Opt[T]`, or None if `ty` is not Opt."""
        layout = self._tagged_layout(ty)
        if layout is None or [case for case, _p in layout] != ["None", "Some"]:
            return None
        return next(payload for case, payload in layout if case == "Some")

    def _nullish_type(self, node: dict, scope: _Scope) -> str | None:
        payload = self._opt_payload(self._infer_type(node.get("left"), scope))
        if payload is None:
            raise EmitError("`??` needs an Opt value on its left")
        return payload

    def _nullish_expr(self, node: dict, scope: _Scope, where: str) -> _E:
        """`a ?? b` on the tagged-cell model: read the tag, take the payload.

        `Opt` is `[u32 tag][pad][slot payload]` with `None` = 0 and `Some` = 1,
        so nullish coalescing is one load and a branch. It is lowerable exactly
        when the Opt value is *in* the module; an `Opt` returned by a required
        service never gets here — the scalar coeffect boundary rejects it first.
        """
        left_node, right_node = node.get("left"), node.get("right")
        left_ty = self._infer_type(left_node, scope)
        payload_ty = self._opt_payload(left_ty)
        if payload_ty is None:
            raise EmitError(
                f"{where}: `??` needs an Opt value on its left, got {left_ty!r}"
            )
        # Hold the Opt cell in a scratch that a nested allocation on either
        # side (or an outer allocation this `??` is a sub-expression of) cannot
        # clobber.
        tmp = self._acquire_tmp()
        try:
            left = self._expr(left_node, scope, where, left_ty)
            right = self._expr(right_node, scope, where, payload_ty)
            if right.ty != payload_ty:
                raise EmitError(
                    f"{where}: the `??` default is {right.ty!r} but the Opt carries "
                    f"{payload_ty!r}"
                )
            payload = self._slot_load(
                f"(i32.add (local.get ${tmp}) (i32.const {_SLOT}))", payload_ty)
            wat = (
                f"{left.wat}\n      (local.set ${tmp})\n"
                f"      (if (result {_wasm_ty(payload_ty)})\n"
                f"        (i32.eq (i32.load (local.get ${tmp})) (i32.const 1))\n"
                f"        (then {payload})\n"
                f"        (else {right.wat}))"
            )
        finally:
            self._release_tmp()
        return _E(wat, payload_ty)

    def _trap_free(self, node: Any, scope: _Scope) -> bool:
        return _trap_free_operand(node, lambda n: self._infer_type(n, scope))

    def _float_operand(self, node: Any, scope: _Scope, where: str) -> str:
        """Lower `node` as a native f64, converting an Int/Int32 operand.

        The checker widens implicitly at a Float site (docs/arithmetic.md:
        Int32 -> Int -> Float), and the IR marks a *standalone* conversion with
        `widen`, but a binary node leaves the Int side unmarked (`1 < x` with
        `x: Float`). So the conversion happens here, at the operation, which is
        where every tier's host would do it.
        """
        value = self._expr(node, scope, where)
        if value.ty == "Float":
            return value.wat
        if value.ty == "Int":
            return f"(f64.convert_i64_s {value.wat})"
        if value.ty == "Int32":
            return f"(f64.convert_i32_s {value.wat})"
        raise EmitError(
            f"{where}: cannot use a {value.ty!r} value in Float arithmetic or "
            f"comparison on this tier")

    def _bin_expr(self, node: dict, scope: _Scope, where: str) -> _E:
        op = node.get("op")
        if op == "??":
            return self._nullish_expr(node, scope, where)
        left_node = node.get("left")
        right_node = node.get("right")
        left_ty = self._infer_type(left_node, scope)
        right_ty = self._infer_type(right_node, scope)
        if op in ("==", "===", "!=", "!==") and left_ty == "Str" and right_ty == "Str":
            left = self._expr(left_node, scope, where, "Str")
            right = self._expr(right_node, scope, where, "Str")
            wat = f"{left.wat}\n      {right.wat}\n      (call $str_eq)"
            if op in ("!=", "!=="):
                wat += "\n      (i32.eqz)"
            return _E(wat, "Bool")
        if op == "+" and left_ty == "Str" and right_ty == "Str":
            left = self._expr(left_node, scope, where, "Str")
            right = self._expr(right_node, scope, where, "Str")
            return _E(f"{left.wat}\n      {right.wat}\n      (call $str_concat)", "Str")
        if op == "+" and _is_list_type(left_ty) and left_ty == right_ty:
            left = self._expr(left_node, scope, where, left_ty)
            right = self._expr(right_node, scope, where, right_ty)
            return _E(f"{left.wat}\n      {right.wat}\n      (call $list_concat)", left_ty)
        # Float comparison and equality are native f64 instructions. Either
        # operand being Float makes the site a Float site (the checker widens
        # the Int side implicitly, docs/arithmetic.md), and IEEE semantics are
        # exactly what the host instructions implement (NaN != NaN, -0.0 == 0.0).
        if op in _CMP_SUFFIX and (left_ty == "Float" or right_ty == "Float"):
            numeric = ("Int", "Int32", "Float")
            if left_ty not in numeric or right_ty not in numeric:
                raise EmitError(
                    f"{where}: cannot compare {left_ty!r} with {right_ty!r} on this tier")
            left = self._float_operand(left_node, scope, where)
            right = self._float_operand(right_node, scope, where)
            suffix = {"==": "eq", "===": "eq", "!=": "ne", "!==": "ne",
                      "<": "lt", ">": "gt", "<=": "le", ">=": "ge"}[op]
            return _E(f"{left}\n      {right}\n      (f64.{suffix})", "Bool")
        if op in ("<", ">", "<=", ">=") and left_ty == "Str" and right_ty == "Str":
            # Str ordering is code-point order on every tier; byte order over
            # UTF-8 is the same order, so `$str_cmp` (-1/0/1) is compared to 0.
            left = self._expr(left_node, scope, where, "Str")
            right = self._expr(right_node, scope, where, "Str")
            suffix = {"<": "lt_s", ">": "gt_s", "<=": "le_s", ">=": "ge_s"}[op]
            return _E(f"{left.wat}\n      {right.wat}\n      (call $str_cmp)\n"
                      f"      (i32.const 0)\n      (i32.{suffix})", "Bool")
        if op in ("<", ">", "<=", ">=") and not (
                left_ty == right_ty and left_ty in ("Int", "Int32")):
            raise EmitError(
                f"{where}: relational operator {op!r} is only lowerable for "
                f"Int/Int32/Float/Str")
        if op in ("&&", "||") and (left_ty != "Bool" or right_ty != "Bool"):
            raise EmitError(f"{where}: logical operator {op!r} is only lowerable for Bool")
        if op in ("&&", "||") and not self._trap_free(right_node, scope):
            # item 458. `&&`/`||` SHORT-CIRCUIT: the right operand runs only
            # when the left one has not already decided the answer. Every other
            # tier gets that from its host operator (`and`/`&&`); wasm has no
            # such instruction, and `i32.and`/`i32.or` are STRICT, so a right
            # operand that traps executed anyway and this tier — alone — gave a
            # different answer for a guard the other five compile and run. The
            # three shapes that reach it are the ordinary ones:
            # `d != 0 && n % d == 0` (`i64.rem_s` traps on a zero divisor),
            # `i < xs.length() && xs[i] > 0` (an out-of-range slot load), and
            # `big && n * n > 0` (the checked `$int_mul` at the Int edge).
            #
            # The lowering is a branch, the same folded `(if (result …))`
            # skeleton `??` and the ternary already use on this tier, so all
            # three control-flow forms agree by construction.
            left = self._expr(left_node, scope, where, "Bool")
            right = self._expr(right_node, scope, where, "Bool")
            if _is_unit_type(left.ty) or _is_unit_type(right.ty):
                raise EmitError(f"{where}: void operand in binary expression")
            arms = (f"(then {right.wat})\n        (else (i32.const 0))"
                    if op == "&&" else
                    f"(then (i32.const 1))\n        (else {right.wat})")
            return _E(f"{left.wat}\n      (if (result i32)\n        {arms})", "Bool")
        if op in ("==", "===", "!=", "!==") and (left_ty not in ("Int", "Int32", "Bool") or right_ty not in ("Int", "Int32", "Bool")):
            raise EmitError(
                f"{where}: equality on this tier is lowerable for Int, Int32, "
                f"Bool, Float, and Str")
        if op in ("==", "===", "!=", "!==") and left_ty != right_ty:
            # Int (i64), Int32 (i32) and Bool (i32) are distinct wasm types, and
            # no comparison instruction spans two widths — say so rather than
            # emit a module that does not validate. (The checker already forbids
            # mixing Int32 with Int, so a mixed comparison here is Int/Bool.)
            raise EmitError(
                f"{where}: cannot compare {left_ty!r} with {right_ty!r} on this "
                f"tier — Int is 64-bit and Int32/Bool are 32-bit")
        # Float arithmetic. `/` is true division, so it is Float even over two
        # Ints (docs/arithmetic.md), and any Float operand makes the site a
        # Float site. The values are native f64s here; `%` is C fmod semantics,
        # for which wasm has no instruction, so it calls `$f64_mod`.
        if op in ("+", "-", "*", "/", "%") and (
                op == "/" or node.get("operands") == "Float"
                or left_ty == "Float" or right_ty == "Float"):
            numeric = ("Int", "Int32", "Float")
            if left_ty not in numeric or right_ty not in numeric:
                raise EmitError(
                    f"{where}: arithmetic operator {op!r} is not lowerable over "
                    f"{left_ty!r}/{right_ty!r} on this tier")
            left = self._float_operand(left_node, scope, where)
            right = self._float_operand(right_node, scope, where)
            if op == "%":
                return _E(f"{left}\n      {right}\n      (call $f64_mod)", "Float")
            instr = {"+": "f64.add", "-": "f64.sub",
                     "*": "f64.mul", "/": "f64.div"}[op]
            return _E(f"{left}\n      {right}\n      ({instr})", "Float")
        if op in ("+", "-", "*", "/", "%") and not (
                left_ty == right_ty and left_ty in ("Int", "Int32")):
            raise EmitError(f"{where}: arithmetic operator {op!r} is only lowerable for Int/Int32")
        if op not in _BINARY_OPS:
            raise EmitError(f"{where}: unsupported binary operator {op!r}")
        # `expected` is the *operand* type, which is also what picks the
        # instruction: `i64.eq` and `i32.eq` are the same comparison at two
        # widths, and only the operands say which.
        if op in _BOOL_OPS or (op in _CMP_SUFFIX and left_ty == "Bool" and right_ty == "Bool"):
            operand_ty = "Bool"
        elif left_ty == "Int32" and right_ty == "Int32":
            operand_ty = "Int32"
        else:
            operand_ty = "Int"
        left = self._expr(left_node, scope, where, operand_ty)
        right = self._expr(right_node, scope, where, operand_ty)
        if _is_unit_type(left.ty) or _is_unit_type(right.ty):
            raise EmitError(f"{where}: void operand in binary expression")
        instruction = _bin_instr(op, operand_ty)
        if instruction is None:
            raise EmitError(
                f"{where}: {op!r} is not lowerable over {operand_ty} on this tier")
        result_ty = "Bool" if op in _COMPARISON_OPS else operand_ty
        folded = _fold_int_const(op, operand_ty, left.wat, right.wat)
        if folded is not None:
            return _E(folded, result_ty)
        return _E(f"{left.wat}\n      {right.wat}\n      ({instruction})", result_ty)

    def _un_expr(self, node: dict, scope: _Scope, where: str) -> _E:
        op = node.get("op")
        operand_ty = "Bool" if op == "!" else self._infer_type(node.get("operand"), scope)
        operand = self._expr(node.get("operand"), scope, where, operand_ty)
        if _is_unit_type(operand.ty):
            raise EmitError(f"{where}: void operand in unary expression")
        if op == "!":
            return _E(f"{operand.wat}\n      (i32.eqz)", "Bool")
        if op == "~":
            # Int32 bitwise complement (item 366): xor with -1. A bit op, so it
            # never traps; the operand is Int32 (the checker guarantees it).
            return _E(f"{operand.wat}\n      (i32.const -1)\n      (i32.xor)", "Int32")
        if op == "-":
            if operand.ty == "Float":
                # Float negation is total, including at -0.0 (f64.neg flips
                # the sign bit) and NaN (sign is irrelevant to the value).
                return _E(f"(f64.neg {operand.wat})", "Float")
            # negation is a subtraction from zero, and `0 - MIN` overflows: it
            # goes through the checked helper like any other subtraction, at the
            # operand's width (docs/arithmetic.md).
            width = "i32" if operand.ty == "Int32" else "i64"
            # item 432(g): `-5` is a constant subtraction from zero, so the same
            # fold applies; `-Int.MIN` overflows and therefore does not fold,
            # keeping its runtime trap.
            folded = _fold_int_const("-", operand.ty, f"({width}.const 0)", operand.wat)
            if folded is not None:
                return _E(folded, operand.ty)
            if operand.ty == "Int32":
                return _E(f"(i32.const 0)\n      {operand.wat}\n      (call $int32_sub)", "Int32")
            return _E(f"(i64.const 0)\n      {operand.wat}\n      (call $int_sub)", "Int")
        raise EmitError(f"{where}: unsupported unary operator {op!r}")

    def _inline_arrow(self, arrow: dict, args: list, scope: _Scope, where: str) -> _E:
        """Inline a local arrow call. Arrows can't escape this tier (no
        lowerable function type), so `let f = x => …; f(a)` is beta-reduced:
        bind args to per-arrow param locals, read mutable captures from their
        bind-time snapshot, then emit the body."""
        aid = arrow.get("_aid")
        params = arrow.get("params") or []
        if len(args) != len(params):
            raise EmitError(f"{where}: arrow expects {len(params)} argument(s), got {len(args)}")
        sets: list[str] = []
        inner = _Scope(dict(scope.slots), dict(scope.types))
        for p, a in zip(params, args):
            av = self._expr(a, scope, where)
            self._declare_local(f"ap_{p}_{aid}", av.ty, where)
            sets.append(f"{av.wat}\n      (local.set $ap_{p}_{aid})")
            inner.slots[p] = f"(local.get $ap_{p}_{aid})"
            inner.types[p] = av.ty
        for c in arrow.get("captures") or []:
            inner.slots[c] = f"(local.get $cap_{c}_{aid})"  # bind-time snapshot
        body = self._expr(arrow.get("body"), inner, where)
        wat = "\n      ".join(sets + [body.wat]) if sets else body.wat
        return _E(wat, body.ty)

    def _call_expr(self, node: dict, scope: _Scope, where: str, expected: str | None = None) -> _E:
        callee = node.get("callee") or {}
        arrow = self._arrow_callee(callee)
        if arrow is not None:
            return self._inline_arrow(arrow, node.get("args") or [], scope, where)
        if callee.get("kind") != "var":
            raise EmitError(f"{where}: only direct function calls are lowerable on this tier")
        name = _ident(callee.get("name"), f"{where}: callee")
        if name == "Some":  # built-in Opt Some(x)
            args = node.get("args") or []
            if len(args) != 1:
                raise EmitError(f"{where}: Some expects one argument")
            payload = args[0]
            ty = (expected if self._tagged_layout(expected) is not None
                  else f"Opt[{self._infer_type(payload, scope) or 'Int'}]")
            return self._make_tagged(ty, "Some", payload, scope, where)
        sig = self.fn_sigs.get(name) or self.extern_sigs.get(name)
        if sig is None:
            self._refuse_bodyless_extern(name, where)
            raise EmitError(f"{where}: callee {name!r} is not a lowerable function")
        args = node.get("args") or []
        if len(args) != len(sig["params"]):
            raise EmitError(f"{where}: {name} expects {len(sig['params'])} argument(s), got {len(args)}")
        parts: list[str] = []
        for arg, param_ty in zip(args, sig["params"]):
            value = self._expr(arg, scope, where, param_ty)
            if _is_unit_type(value.ty):
                raise EmitError(f"{where}: void expression used as an argument")
            parts.append(value.wat)
        parts.append(f"(call {_uid('fn', name)})")
        return _E("\n      ".join(parts), sig["returns"])

    def _builtin_expr(self, node: dict, scope: _Scope, where: str,
                      expected: str | None = None) -> _E:
        method = node.get("method")
        target_node = node.get("target")
        target_ty = self._infer_type(target_node, scope)
        args = node.get("args") or []
        # The total forms (docs/arithmetic.md): same value as the faulting
        # operation where it fits, Err(reason) instead of the trap otherwise
        # — `fail` is refused in a pure fn, so the error travels as a value.
        # Both operands are evaluated once into scratch slots; each branch
        # allocates its own tagged cell.
        if method in _CHECKED_FORMS:
            ty = expected if self._tagged_layout(expected) is not None else "Result[Int, Str]"
            if self._tagged_layout(ty) is None:
                raise EmitError(f"{where}: {ty!r} is not a tagged union")
            # the operands are Int *values* (i64), so they get their own i64
            # locals rather than the i32 scratch slots the tagged cells use;
            # the names were minted per-node by `_collect_cdiv_locals`
            tmp_a = f"cdiv_{node['_cdiv']}_a"
            tmp_b = f"cdiv_{node['_cdiv']}_b"
            self._declare_local(tmp_a, "Int", where)
            self._declare_local(tmp_b, "Int", where)
            left = self._expr(target_node, scope, where, "Int")
            right = self._expr(args[0], scope, where, "Int")
            read_a = f"(local.get ${tmp_a})"
            read_b = f"(local.get ${tmp_b})"
            if method in _CHECKED_ARITH:
                # The value is computed first, then the same overflow test the
                # trapping `$int_add/$int_sub/$int_mul` helpers run decides
                # between the Ok and Err cells. For multiply the test must not
                # divide when the left operand is zero (that traps), so the
                # zero case is branched out before the readback; `Int.MIN * -1`
                # is named before it for the same reason `$int_mul` names it.
                tmp_r = f"cdiv_{node['_cdiv']}_r"
                self._declare_local(tmp_r, "Int", where)
                read_r = f"(local.get ${tmp_r})"
                value = {
                    "checked_add": f"(i64.add {read_a} {read_b})",
                    "checked_sub": f"(i64.sub {read_a} {read_b})",
                    "checked_mul": f"(i64.mul {read_a} {read_b})",
                }[method]
                ok_cell = self._make_tagged(
                    ty, "Ok", {"kind": "__wat", "wat": read_r, "ty": "Int"},
                    scope, where)
                err_cell = self._make_tagged(
                    ty, "Err",
                    {"kind": "lit", "value": _INT_OVERFLOW_MSG},
                    scope, where)
                if method == "checked_add":
                    overflow = (f"(i64.lt_s (i64.and (i64.xor {read_a} {read_r}) "
                                f"(i64.xor {read_b} {read_r})) (i64.const 0))")
                elif method == "checked_sub":
                    overflow = (f"(i64.lt_s (i64.and (i64.xor {read_a} {read_b}) "
                                f"(i64.xor {read_a} {read_r})) (i64.const 0))")
                else:
                    overflow = (f"(if (result i32)\n"
                                f"          (i32.or (i64.eqz {read_a}) (i64.eqz {read_b}))\n"
                                f"          (then (i32.const 0))\n"
                                f"          (else (if (result i32)\n"
                                f"            (i32.or\n"
                                f"              (i32.and (i64.eq {read_a} "
                                f"(i64.const -9223372036854775808)) "
                                f"(i64.eq {read_b} (i64.const -1)))\n"
                                f"              (i32.and (i64.eq {read_a} (i64.const -1)) "
                                f"(i64.eq {read_b} (i64.const -9223372036854775808))))\n"
                                f"            (then (i32.const 1))\n"
                                f"            (else (i64.ne (i64.div_s {read_r} {read_b}) "
                                f"{read_a})))))")
                wat = (f"{left.wat}\n      (local.set ${tmp_a})\n"
                       f"      {right.wat}\n      (local.set ${tmp_b})\n"
                       f"      {value}\n      (local.set ${tmp_r})\n"
                       f"      (if (result i32)\n"
                       f"        {overflow}\n"
                       f"        (then {err_cell.wat})\n"
                       f"        (else {ok_cell.wat}))")
                return _E(wat, ty)
            quotient = {
                "checked_div_trunc": f"(i64.div_s {read_a} {read_b})",
                "checked_div_floor": f"(call $int_div_floor {read_a} {read_b})",
                "checked_div_euclid": f"(call $int_div_euclid {read_a} {read_b})",
                "checked_mod": f"(call $int_mod {read_a} {read_b})",
            }[method]
            ok_cell = self._make_tagged(
                ty, "Ok",
                {"kind": "__wat", "wat": quotient, "ty": "Int"},
                scope, where)
            err_cell = self._make_tagged(
                ty, "Err",
                {"kind": "lit", "value": _DIV_ZERO_MSG},
                scope, where)
            # A zero divisor is not the only input with no quotient:
            # `Int.MIN / -1` is 2^63, one past Int.MAX. `i64.div_s` TRAPS on
            # it, and so do `$int_div_floor`/`$int_div_euclid` through the same
            # instruction — so this tier faulted where py/ts/go/rust/java all
            # answer Err("revl: Int overflow"). A `checked_*` that can still
            # fault is not checked, so the case is named here as a value.
            # `checked_mod` is exempt: its answer at that divisor is 0.
            if method == "checked_mod":
                inner = ok_cell.wat
            else:
                overflow_cell = self._make_tagged(
                    ty, "Err",
                    {"kind": "lit", "value": _INT_OVERFLOW_MSG},
                    scope, where)
                inner = (f"(if (result i32)\n"
                         f"        (i32.and\n"
                         f"          (i64.eq {read_a} (i64.const -9223372036854775808))\n"
                         f"          (i64.eq {read_b} (i64.const -1)))\n"
                         f"        (then {overflow_cell.wat})\n"
                         f"        (else {ok_cell.wat}))")
            wat = (f"{left.wat}\n      (local.set ${tmp_a})\n"
                   f"      {right.wat}\n      (local.set ${tmp_b})\n"
                   f"      (if (result i32)\n"
                   f"        (i64.eqz {read_b})\n"
                   f"        (then {err_cell.wat})\n"
                   f"        (else {inner}))")
            return _E(wat, ty)
        if method == "length":
            target = self._expr(target_node, scope, where, target_ty)
            if target_ty not in ("Str", "Bytes") and not _is_list_type(target_ty):
                raise EmitError(f"{where}: length is only lowerable on Str/Bytes/List")
            # A `Str` counts code points (docs/strings.md), decoding UTF-8; a
            # `Bytes` or `List` counts its elements from the u32 prefix, which
            # is the byte/element count.
            if target_ty == "Str":
                return _E(f"(i64.extend_i32_u (call $str_cp_length {target.wat}))", "Int")
            return _E(f"(i64.extend_i32_u (i32.load {target.wat}))", "Int")
        # Int/Int32 width conversions (docs/arithmetic.md). Widening Int32 -> Int
        # is a sign-extend; narrowing Int -> Int32 traps out of the i32 range
        # through `$int32_narrow` before wrapping (the fault every tier gives).
        # The Str form (parse) is handled below.
        if method == "to_int" and target_ty == "Int32":
            target = self._expr(target_node, scope, where, "Int32")
            return _E(f"(i64.extend_i32_s {target.wat})", "Int")
        if method == "to_int32":
            target = self._expr(target_node, scope, where, "Int")
            return _E(f"(call $int32_narrow {target.wat})", "Int32")
        if method == "push":
            if not _is_list_type(target_ty):
                raise EmitError(f"{where}: push is only lowerable on List values")
            target = self._expr(target_node, scope, where, target_ty)
            elem_ty = _list_elem(target_ty)
            arg = self._expr(args[0], scope, where, elem_ty)
            # $list_push writes one 8-byte slot and never learns the element
            # type, so a Float is stored as its bit pattern and a non-Int
            # scalar/pointer is zero-extended, exactly as `_slot_store` does.
            elem = self._slot_value(arg.wat, elem_ty)
            return _E(f"{target.wat}\n      {elem}\n      (call $list_push)", target_ty)
        if method == "concat":
            if target_ty not in ("Str", "Bytes") and not _is_list_type(target_ty):
                raise EmitError(f"{where}: concat is only lowerable on Str/Bytes/List")
            target = self._expr(target_node, scope, where, target_ty)
            arg = self._expr(args[0], scope, where, target_ty)
            helper = "$str_concat" if target_ty in ("Str", "Bytes") else "$list_concat"
            return _E(f"{target.wat}\n      {arg.wat}\n      (call {helper})", target_ty)
        if method == "slice":
            if target_ty not in ("Str", "Bytes") and not _is_list_type(target_ty):
                raise EmitError(f"{where}: slice is only lowerable on Str/Bytes/List")
            target = self._expr(target_node, scope, where, target_ty)
            start = self._expr(args[0], scope, where, "Int")
            end = self._expr(args[1], scope, where, "Int")
            # Str slices on code-point boundaries; Bytes on byte offsets; List
            # on element offsets (docs/strings.md).
            if target_ty == "Str":
                helper = "$str_cp_slice"
            elif target_ty == "Bytes":
                helper = "$str_slice"
            else:
                helper = "$list_slice"
            return _E(f"{target.wat}\n      {start.wat}\n      {end.wat}\n      (call {helper})", target_ty)
        if method == "charAt":
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(f"{where}: charAt is only lowerable on Str/Bytes")
            target = self._expr(target_node, scope, where, target_ty)
            arg = self._expr(args[0], scope, where, "Int")
            # Str returns the whole scalar at a code-point index (docs/strings.md);
            # Bytes returns the single byte at a byte index.
            helper = "$str_cp_char_at" if target_ty == "Str" else "$str_char_at"
            return _E(f"{target.wat}\n      {arg.wat}\n      (call {helper})", "Str")
        if method == "charCodeAt":
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(f"{where}: charCodeAt is only lowerable on Str/Bytes")
            target = self._expr(target_node, scope, where, target_ty)
            arg = self._expr(args[0], scope, where, "Int")
            # Str decodes the UTF-8 scalar value at a code-point index; Bytes
            # reads the raw byte (docs/strings.md).
            helper = "$str_cp_char_code_at" if target_ty == "Str" else "$str_char_code_at"
            return _E(f"{target.wat}\n      {arg.wat}\n      (call {helper})", "Int")
        # Codepoint-at-index scan (item 276, docs/stdlib-2.0.md §Str.codepoint_at):
        # the Unicode scalar at code-point index i, via the same UTF-8-decoding
        # helper as charCodeAt.
        if method == "codepoint_at":
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(f"{where}: codepoint_at is only lowerable on Str/Bytes")
            target = self._expr(target_node, scope, where, target_ty)
            arg = self._expr(args[0], scope, where, "Int")
            helper = "$str_cp_char_code_at" if target_ty == "Str" else "$str_char_code_at"
            return _E(f"{target.wat}\n      {arg.wat}\n      (call {helper})", "Int")
        # Single-character ASCII classifiers (item 233, docs/stdlib-2.0.md
        # §Str.is_alnum), the same per-character contract the py/ts/go/java
        # tiers lower inline: exactly one ASCII code point in the class; an
        # empty or multi-code-point receiver is false, never a fault.
        if method in ("is_digit", "is_alpha", "is_alnum", "is_space"):
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(
                    f"{where}: {method} is only lowerable on Str/Bytes values")
            target = self._expr(target_node, scope, where, target_ty)
            cls = {"is_digit": 0, "is_alpha": 1, "is_alnum": 2, "is_space": 3}[method]
            return _E(f"{target.wat}\n      (i32.const {cls})\n      "
                      f"(call $str_char_class)", "Bool")
        if method in ("div_trunc", "div_floor", "div_euclid", "mod"):
            # Integer division and modulo (docs/arithmetic.md). i64.div_s
            # already truncates; the other three go through helpers so every
            # tier computes the same thing rather than inheriting a host rule.
            target = self._expr(target_node, scope, where, "Int")
            arg = self._expr(args[0], scope, where, "Int")
            if method == "div_trunc":
                return _E(f"(i64.div_s {target.wat} {arg.wat})", "Int")
            call = {"div_floor": "$int_div_floor",
                    "div_euclid": "$int_div_euclid",
                    "mod": "$int_mod"}[method]
            return _E(f"(call {call} {target.wat} {arg.wat})", "Int")
        # The specified Float math surface (docs/arithmetic.md, "Float math").
        # f64.sqrt/abs/floor/ceil/trunc/min/max are the IEEE operations the
        # other tiers compute (NaN through, -0.0 below +0.0 for min/max).
        # `round` is half away from zero, which f64.nearest is not, so it is a
        # helper. Float -> Int is i64.trunc_f64_s, which traps on NaN, an
        # infinity and a value outside the i64 range: the specified fault,
        # without the message a wasm trap cannot carry.
        if method in _WASM_FLOAT_MATH:
            if target_ty != "Float":
                raise EmitError(f"{where}: {method} is only lowerable on Float")
            target = self._expr(target_node, scope, where, "Float")
            if method in ("min", "max"):
                arg = self._expr(args[0], scope, where, "Float")
                return _E(f"(f64.{method} {target.wat} {arg.wat})", "Float")
            if method == "round":
                return _E(f"(call $f64_round {target.wat})", "Float")
            return _E(f"(f64.{method} {target.wat})", "Float")
        if method in ("floor_to_int", "trunc_to_int", "round_to_int"):
            if target_ty != "Float":
                raise EmitError(f"{where}: {method} is only lowerable on Float")
            target = self._expr(target_node, scope, where, "Float")
            whole = {"floor_to_int": f"(f64.floor {target.wat})",
                     "trunc_to_int": target.wat,
                     "round_to_int": f"(call $f64_round {target.wat})"}[method]
            return _E(f"(i64.trunc_f64_s {whole})", "Int")
        if method == "to_float":
            if target_ty != "Int":
                raise EmitError(f"{where}: to_float is only lowerable on Int")
            target = self._expr(target_node, scope, where, "Int")
            return _E(f"(f64.convert_i64_s {target.wat})", "Float")
        if method == "to_str":
            # The rendering builtin (docs/stdlib-2.0.md §Int.to_str). The Int
            # helper renders Int.MIN exactly by dividing the negated bit pattern
            # as unsigned; the Float form is the same canonical renderer an
            # interpolation of a Float uses (`$f64_to_str`), so the two
            # spellings agree byte for byte.
            if target_ty == "Float":
                target = self._expr(target_node, scope, where, "Float")
                return _E(f"(call $f64_to_str {target.wat})", "Str")
            if target_ty != "Int":
                raise EmitError(f"{where}: to_str is only lowerable on Int/Float")
            target = self._expr(target_node, scope, where, "Int")
            return _E(f"(call $int_to_str {target.wat})", "Str")
        if method == "to_char":
            # The reverse of `codepoint_at` (issue #2285, docs/stdlib-2.0.md
            # §Int.to_char): the UTF-8 encoding of a Unicode scalar value as a
            # fresh one-code-point Str, "" for anything else.
            if target_ty != "Int":
                raise EmitError(f"{where}: to_char is only lowerable on Int")
            target = self._expr(target_node, scope, where, "Int")
            return _E(f"(call $str_of_code_point {target.wat})", "Str")
        if method == "to_int" and target_ty == "Str":
            # Str.to_int (FR-9, docs/stdlib-2.0.md §Str.to_int): the runtime
            # helper parses ASCII digits (leading `-` allowed) and returns the
            # Opt[Int] tagged cell — None for empty/partial/`+` spellings and
            # for out-of-i64-range magnitudes (Int.MIN itself parses).
            target = self._expr(target_node, scope, where, "Str")
            return _E(f"(call $str_to_int {target.wat})", "Opt[Int]")
        if method == "startsWith" or method == "endsWith":
            # The prefix/suffix probes (FR-6): byte comparisons are exact for
            # valid UTF-8 prefixes, and both helpers return the tier's Bool
            # (an i32 0/1).
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(f"{where}: {method} is only lowerable on Str/Bytes")
            target = self._expr(target_node, scope, where, target_ty)
            arg = self._expr(args[0], scope, where, "Str")
            helper = "$str_starts_with" if method == "startsWith" else "$str_ends_with"
            return _E(f"{target.wat}\n      {arg.wat}\n      (call {helper})", "Bool")
        if method == "indexOf":
            # Byte-scan the haystack for the needle; `$str_index_of` returns a
            # code-point index (or -1), matching py/ts. The i32 result is
            # sign-extended so -1 crosses to the tier's Int as -1.
            # `indexOf(v, from)` (issue #3512) calls the `_from` helper of the
            # same receiver with the i64 start index last.
            frm = ""
            if len(args) == 2:
                if target_ty == "Bytes":
                    raise EmitError(
                        f"{where}: indexOf with a start index is Str/List-only")
                frm = "\n      " + self._expr(args[1], scope, where, "Int").wat
            sfx = "from" if frm else "of"
            if _is_list_type(target_ty) and _list_elem(target_ty) in _INDEX_OF_ELEMS:
                # List.indexOf: the first slot equal to the needle, by the
                # element's own equality (Str bytes, or the slot's i64 pattern
                # for Int/Int32/Bool); -1 when absent.
                elem = _list_elem(target_ty)
                target = self._expr(target_node, scope, where, target_ty)
                arg = self._expr(args[0], scope, where, elem)
                if arg.ty != elem:
                    raise EmitError(
                        f"{where}: indexOf needle is {arg.ty!r} but the List "
                        f"carries {elem!r}")
                if elem == "Str":
                    return _E(f"{target.wat}\n      {arg.wat}{frm}\n      "
                              f"(call $list_index_{sfx}_str)\n      (i64.extend_i32_s)",
                              "Int")
                return _E(f"{target.wat}\n      {self._slot_value(arg.wat, elem)}{frm}\n      "
                          f"(call $list_index_{sfx}_slot)\n      (i64.extend_i32_s)",
                          "Int")
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(
                    f"{where}: indexOf is not lowerable on this tier yet for List — "
                    f"the element comparison has no representation here for "
                    f"{target_ty!r} (only List[Str]/List[Int]/List[Int32]/"
                    f"List[Bool] have one); use a hosted backend")
            target = self._expr(target_node, scope, where, target_ty)
            arg = self._expr(args[0], scope, where, "Str")
            return _E(f"{target.wat}\n      {arg.wat}{frm}\n      (call $str_index_{sfx})\n      (i64.extend_i32_s)", "Int")
        if method == "split":
            # Str.split(sep) → List[Str]: a fresh list of freshly allocated
            # pieces over the bump heap (docs/stdlib-2.0.md §split).
            if target_ty not in ("Str", "Bytes"):
                raise EmitError(f"{where}: split is only lowerable on Str")
            target = self._expr(target_node, scope, where, target_ty)
            arg = self._expr(args[0], scope, where, "Str")
            return _E(f"{target.wat}\n      {arg.wat}\n      (call $str_split)", "List[Str]")
        if method == "join":
            # List[Str].join(sep) → Str: receiver is the list, argument the
            # separator (docs/stdlib-2.0.md §join).
            if not _is_list_type(target_ty) or _list_elem(target_ty) != "Str":
                raise EmitError(f"{where}: join is only lowerable on List[Str]")
            target = self._expr(target_node, scope, where, target_ty)
            arg = self._expr(args[0], scope, where, "Str")
            return _E(f"{target.wat}\n      {arg.wat}\n      (call $str_join)", "Str")
        # The Map value type (docs/stdlib-2.0.md §Map): refused with the
        # named tier error, like indexOf — the canonical-ABI model carries
        # only Int/Bool/String/List, and a persistent map needs a richer
        # value model than that. An honest refusal beats a miscompile.
        if method in ("set", "lookup", "has", "size", "keys", "remove"):
            raise EmitError(
                f"{where}: `{method}` is not lowerable on this tier yet — "
                f"the Map value type has no representation here; use a hosted backend")
        if method in ("text", "bytes"):
            raise EmitError(f"{where}: {_utf8_pair_refusal(method)}")
        raise EmitError(f"{where}: unsupported builtin method {method!r}")

    def _field_expr(self, node: dict, scope: _Scope, where: str) -> _E:
        target_ty = self._infer_type(node.get("target"), scope)
        # Component positions intentionally spell `.length` as a `field` node,
        # not a `len` node (lower.py: `len` is produced only in fn bodies). A
        # `Str`/`Bytes`/`List` `.length` reaching here as a field is the same
        # property-form length as `_len_expr` handles, so route it through the
        # identical code-point path — otherwise a multibyte `Str` literal errors
        # (no record fields) or would fold to its UTF-8 byte count (item 104).
        # Gated on a sized type so a record whose field is literally named
        # `length` still reads its slot below.
        if node.get("name") == "length" and (
            target_ty in ("Str", "Bytes") or _is_list_type(target_ty)
        ):
            return self._len_expr(node, scope, where)
        fields = self._record_fields(target_ty)
        if fields is None:
            raise EmitError(f"{where}: field access on non-record type {target_ty!r}")
        name = _ident(node.get("name"), f"{where}: field")
        if name not in fields:
            raise EmitError(f"{where}: record {target_ty!r} has no field {name!r}")
        field_ty = fields[name]
        if _is_unit_type(field_ty):
            raise EmitError(f"{where}: cannot access void record field {name!r}")
        target = self._expr(node.get("target"), scope, where, target_ty)
        offset = _SLOT * list(fields).index(name)
        address = (f"(i32.add {target.wat} (i32.const {offset}))"
                   if offset else target.wat)
        return _E(self._slot_load(address, field_ty), field_ty)

    def _index_expr(self, node: dict, scope: _Scope, where: str) -> _E:
        target_ty = self._infer_type(node.get("target"), scope)
        index = self._expr(node.get("index"), scope, where, "Int")
        if target_ty in ("Str", "Bytes"):
            target = self._expr(node.get("target"), scope, where, target_ty)
            return _E(f"{target.wat}\n      {index.wat}\n      (call $str_char_at)", "Str")
        if _is_list_type(target_ty):
            elem_ty = _list_elem(target_ty)
            if _is_unit_type(elem_ty):
                raise EmitError(f"{where}: list of void is not lowerable")
            target = self._expr(node.get("target"), scope, where, target_ty)
            # `$list_slot` narrows the Int index to the i32 address space and
            # TRAPS at or past the element count, so a read past the end faults
            # the way it does on every other tier instead of returning the
            # slot-sized bytes that happened to follow the list.
            address = f"(call $list_slot {target.wat} {index.wat})"
            return _E(self._slot_load(address, elem_ty), elem_ty)
        raise EmitError(f"{where}: indexing is only lowerable for Str and List, got {target_ty!r}")

    def _len_expr(self, node: dict, scope: _Scope, where: str) -> _E:
        target_ty = self._infer_type(node.get("target"), scope)
        if target_ty not in ("Str", "Bytes") and not _is_list_type(target_ty):
            raise EmitError(f"{where}: length is only lowerable for Str/Bytes/List")
        target = self._expr(node.get("target"), scope, where, target_ty)
        # Mirror the `.length()` method path (`_builtin_expr`): a `Str` counts
        # code points by decoding UTF-8 (docs/strings.md), never the raw u32
        # byte-length prefix. `Bytes`/`List` count elements, which *is* the
        # prefix. The property form `x.length` reaches here as a `len` node, so
        # it must make the same distinction the method form does — otherwise a
        # multibyte Str literal folds to its byte count (item 104).
        if target_ty == "Str":
            return _E(f"(i64.extend_i32_u (call $str_cp_length {target.wat}))", "Int")
        return _E(f"(i64.extend_i32_u (i32.load {target.wat}))", "Int")

    def _if_expr(self, node: dict, scope: _Scope, where: str, expected: str | None) -> _E:
        cond = self._expr(node.get("cond"), scope, where, "Bool")
        then_ty = self._infer_type(node.get("then"), scope, expected)
        else_ty = self._infer_type(node.get("else"), scope, expected)
        if then_ty != else_ty:
            raise EmitError(f"{where}: if branches must have the same type on this tier")
        if _is_unit_type(then_ty):
            raise EmitError(f"{where}: void if-expression is not lowerable; use an if statement")
        then_wat = self._expr(node.get("then"), scope, where, then_ty).wat
        else_wat = self._expr(node.get("else"), scope, where, then_ty).wat
        wat = (
            f"{cond.wat}\n"
            f"      (if (result {_wasm_ty(then_ty)})\n"
            f"        (then {then_wat})\n"
            f"        (else {else_wat}))"
        )
        return _E(wat, then_ty)

    def _record_expr(self, node: dict, scope: _Scope, where: str, expected: str | None) -> _E:
        ty = self._record_type(node, scope, expected)
        fields = self._record_fields(ty) or {}
        raw_by_name: dict[str, Any] = {}
        for raw_name, raw_value in node.get("fields") or []:
            raw_by_name[_ident(raw_name, f"{where}: record field")] = raw_value
        # Reserve this record's base-pointer slot *before* lowering the field
        # values: a field that is itself an allocation must land on a deeper
        # scratch, or it would overwrite our base pointer mid-construction.
        tmp = self._acquire_tmp()
        try:
            field_values: list[tuple[str, _E]] = []
            for name, ftype in fields.items():
                raw_value = raw_by_name.get(name)
                if raw_value is None:
                    raise EmitError(f"{where}: record literal is missing field {name!r}")
                value = self._expr(raw_value, scope, where, ftype)
                if _is_unit_type(value.ty):
                    raise EmitError(f"{where}: record field {name!r} is void")
                # The field width has to fit an 8-byte slot: a `Float` field has
                # no value representation here and would store an `f64.const`
                # into an i64 slot — invalid wasm. Recurse the emit-refusal into
                # the constructed field value, as `_check_type` does for a type.
                self._check_type(value.ty, f"{where}: field {name!r}")
                field_values.append((name, value))
            lines = [f"(call $alloc (i32.const {_SLOT * len(field_values)}))",
                     f"(local.set ${tmp})"]
            for position, (name, value) in enumerate(field_values):
                offset = _SLOT * position
                address = (f"(i32.add (local.get ${tmp}) (i32.const {offset}))"
                           if offset else f"(local.get ${tmp})")
                lines.append(self._slot_store(address, value.wat, value.ty))
            lines.append(f"(local.get ${tmp})")
        finally:
            self._release_tmp()
        return _E("\n      ".join(lines), ty)

    def _record_update_expr(self, node: dict, scope: _Scope, where: str,
                            expected: str | None) -> _E:
        """`{r | f = e, ..}` (docs/records.md §2): `r` once, cloned slot for
        slot by `$record_clone`, then each replacement stored over its copy in
        source order. The base is never written, and every replacement that
        reads it sees the un-updated record."""
        ty = self._infer_type(node.get("base"), scope, expected)
        fields = self._record_fields(ty)
        if fields is None:
            raise EmitError(f"{where}: record update on non-record type {ty!r}")
        # The clone's pointer takes this record's scratch before the base and
        # the replacements are lowered, as a literal's does: a replacement that
        # is itself an allocation lands on a deeper scratch.
        tmp = self._acquire_tmp()
        try:
            base = self._expr(node.get("base"), scope, where, ty)
            lines = [f"(call $record_clone {base.wat} (i32.const {_SLOT * len(fields)}))",
                     f"(local.set ${tmp})"]
            for raw_name, raw_value in node.get("updates") or []:
                name = _ident(raw_name, f"{where}: record update field")
                if name not in fields:
                    raise EmitError(f"{where}: record {ty!r} has no field {name!r}")
                value = self._expr(raw_value, scope, where, fields[name])
                if _is_unit_type(value.ty):
                    raise EmitError(f"{where}: record field {name!r} is void")
                self._check_type(value.ty, f"{where}: field {name!r}")
                offset = _SLOT * list(fields).index(name)
                address = (f"(i32.add (local.get ${tmp}) (i32.const {offset}))"
                           if offset else f"(local.get ${tmp})")
                lines.append(self._slot_store(address, value.wat, value.ty))
            lines.append(f"(local.get ${tmp})")
        finally:
            self._release_tmp()
        return _E("\n      ".join(lines), ty)

    # -- tagged unions (variants, Opt, Result): [u32 tag][pad][slot payload] --

    def _make_tagged(self, ty: str | None, case: str, payload_node: Any,
                     scope: _Scope, where: str) -> _E:
        layout = self._tagged_layout(ty)
        if layout is None:
            raise EmitError(f"{where}: {ty!r} is not a tagged union")
        tag = self._tag_of(ty, case)
        payload_ty = next((p for c, p in layout if c == case), None)
        # Acquire before lowering the payload: an allocated payload (a record,
        # list, or nested variant) must not reuse this cell's base pointer.
        tmp = self._acquire_tmp()
        try:
            # the tag is a discriminant, not an Int value: it stays a u32, and
            # the payload slot follows it 8-aligned like every other slot
            lines = [
                f"(call $alloc (i32.const {2 * _SLOT}))",
                f"(local.set ${tmp})",
                f"(i32.store (local.get ${tmp}) (i32.const {tag}))",
            ]
            address = f"(i32.add (local.get ${tmp}) (i32.const {_SLOT}))"
            if payload_node is not None:
                value = self._expr(payload_node, scope, where, payload_ty)
                # The payload width has to fit an 8-byte slot: a `Float` payload
                # (e.g. `Err(-3.4)`) has no value representation here and would
                # store an `f64.const` into an i64 slot — invalid wasm. Recurse
                # the emit-refusal into the constructed payload, the same way
                # `_check_type` does for a declared variant/Opt/Result type.
                self._check_type(value.ty, f"{where}: payload of {ty!r} case {case!r}")
                lines.append(self._slot_store(address, value.wat, value.ty))
            else:
                lines.append(f"(i64.store {address} (i64.const 0))")
            lines.append(f"(local.get ${tmp})")
        finally:
            self._release_tmp()
        return _E("\n      ".join(lines), ty)

    def _adt_expr(self, node: dict, scope: _Scope, where: str, expected: str | None) -> _E:
        ty = self._infer_type(node, scope, expected)
        payload = (node.get("args") or [None])[0]
        return self._make_tagged(ty, node.get("case"), payload, scope, where)

    def _discarded_type(self, node: Any) -> str | None:
        """The `expected` of an expression whose value nobody reads (an
        expression statement, or a `return` from a function with no result):
        "Unit" for a match with an arm that has no value, so the other arms
        drop theirs, and None for everything else."""
        return "Unit" if self._has_void_arm(node) else None

    def _has_void_arm(self, node: Any) -> bool:
        """Is this a match with an arm that calls a function with no result,
        directly or through a nested match?"""
        if not isinstance(node, dict) or node.get("kind") != "match":
            return False
        for arm in node.get("arms") or []:
            body = arm.get("body") or {}
            if self._has_void_arm(body):
                return True
            callee = body.get("callee") or {}
            if body.get("kind") == "call" and callee.get("kind") == "var":
                name = callee.get("name")
                sig = self.fn_sigs.get(name) or self.extern_sigs.get(name)
                if sig is not None and _is_unit_type(sig["returns"]):
                    return True
        return False

    def _match_expr(self, node: dict, scope: _Scope, where: str, expected: str | None) -> _E:
        scrut = self._expr(node.get("scrutinee"), scope, where)
        layout = self._tagged_layout(scrut.ty)
        if layout is None:
            raise EmitError(f"{where}: match scrutinee {scrut.ty!r} is not a tagged union")
        mloc = node.get("_scrut")
        arms = node.get("arms") or []

        def arm_scope(arm: dict) -> _Scope:
            """The arm's body sees its payload binding — and nothing else sees it."""
            bind = arm.get("bind")
            if not bind:
                return scope
            bname = _ident(bind, f"{where}: match bind")
            payload_ty = arm.get("payload_type")
            if payload_ty in (None, "Any"):
                # the arm's own annotation is optional; the variant's layout
                # always knows what this case carries
                payload_ty = next(
                    (payload for case, payload in layout if case == arm.get("pattern")),
                    None)
            if payload_ty == "Any":
                # e.g. an inferred `Result[Any, Any]`: the layout knows no more
                # than the arm did
                payload_ty = None
            inner = _Scope(dict(scope.slots), dict(scope.types))
            inner.slots[bind] = f"(local.get $l_{bname})"
            # An unknown payload defaults to Int, so the binding is read at the
            # full slot width. That is the safe default now that widths differ:
            # a slot is always written as a whole i64 (`_slot_store`), so
            # reading an unknown one as an Int returns the value that was put
            # there — reading it as an i32 would silently keep half of it.
            inner.types[bind] = payload_ty or "Int"
            self._declare_local(f"l_{bname}", inner.types[bind], where)
            return inner

        # the result type has to be inferred *inside* the first arm's scope:
        # `match o { Found(v) => v, … }` has no meaning where `v` is unbound,
        # and there is no `expected` to fall back on in a component body
        result_ty = expected or self._infer_type(
            arms[0].get("body"), arm_scope(arms[0]), expected)
        # The match result flows into an `(if (result W))` whose width W is
        # `_wasm_ty(result_ty)`. A `Float` result has no value representation on
        # this tier (`_wasm_ty` would say i32 while the arm bodies emit
        # `f64.const`), so recurse the emit-refusal into the result type the way
        # `_check_type` does for a declared type — otherwise the module fails
        # wasm validation instead of being honestly refused.
        self._check_type(result_ty, f"{where}: match result")
        # With no result the chain is a plain `(if ...)`: every arm runs and
        # leaves the stack as it found it (issue #4165).
        void = _is_unit_type(result_ty)

        def arm_body(arm: dict) -> str:
            inner = arm_scope(arm)
            arm_node = arm.get("body") or {}
            arm_expected = result_ty
            if void:
                arm_expected = "Unit" if arm_node.get("kind") == "match" else None
            arm_value = self._expr(arm_node, inner, where, arm_expected)
            arm_void = _is_unit_type(arm_value.ty)
            if arm_void and not void:
                raise EmitError(
                    f"{where}: match arm is void but the match result is {result_ty!r}")
            # An arm whose own width disagrees with the match result width would
            # emit a value of the wrong wasm type into the `(if (result W))` —
            # the "match mixing value widths" soundness hole. Refuse it here.
            if not void and _wasm_ty(arm_value.ty) != _wasm_ty(result_ty):
                raise EmitError(
                    f"{where}: match arm has value type {arm_value.ty!r} but the "
                    f"match result is {result_ty!r}; the widths disagree and this "
                    f"tier has no representation to bridge them — the arms must "
                    f"share one lowerable width")
            body = arm_value.wat
            if void and not arm_void:
                body = f"{body}\n      (drop)"
            bind = arm.get("bind")
            if not bind:
                return body
            bname = _ident(bind, f"{where}: match bind")
            payload = self._slot_load(
                f"(i32.add (local.get ${mloc}) (i32.const {_SLOT}))",
                inner.types[bind])
            load = f"(local.set $l_{bname} {payload})"
            return f"{load}\n      {body}"

        wildcard = next((a for a in arms if a.get("pattern") == "_"), None)
        chain = arm_body(wildcard) if wildcard is not None else "(unreachable)"
        result = "" if void else f" (result {_wasm_ty(result_ty)})"
        for arm in reversed([a for a in arms if a.get("pattern") != "_"]):
            tag = self._tag_of(scrut.ty, arm.get("pattern"))
            cond = f"(i32.eq (i32.load (local.get ${mloc})) (i32.const {tag}))"
            chain = (f"(if{result}\n        {cond}\n"
                     f"        (then {arm_body(arm)})\n        (else {chain}))")
        wat = f"{scrut.wat}\n      (local.set ${mloc})\n      {chain}"
        return _E(wat, result_ty)

    def _collect_match_locals(self, node: Any, binds: set, scruts: set) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "match":
                self._match_counter += 1
                node["_scrut"] = f"msc_{self._match_counter}"
                scruts.add(node["_scrut"])
                for arm in node.get("arms") or []:
                    if arm.get("bind"):
                        binds.add(_ident(arm["bind"], "match bind"))
            for value in node.values():
                self._collect_match_locals(value, binds, scruts)
        elif isinstance(node, list):
            for value in node:
                self._collect_match_locals(value, binds, scruts)

    def _collect_cdiv_locals(self, node: Any, names: list) -> None:
        """Mint the i64 locals each total form needs, in the order the bodies
        are lowered — the same pre-pass `_collect_match_locals` does for match
        scratch, since both live in expression position. The arithmetic forms
        need a third local for the computed value, whose sign is part of the
        overflow test."""
        if isinstance(node, dict):
            if node.get("method") in _CHECKED_FORMS:
                # Re-stamp on every emission. The component loop hands the
                # same function body to each component that reaches it, and
                # `emit` can be called twice on one IR: keeping an earlier
                # id would skip the locals for the second copy (#3420).
                self._cdiv_counter += 1
                node["_cdiv"] = self._cdiv_counter
                names.extend([f"cdiv_{self._cdiv_counter}_a",
                              f"cdiv_{self._cdiv_counter}_b"])
                if node.get("method") in _CHECKED_ARITH:
                    names.append(f"cdiv_{self._cdiv_counter}_r")
            for value in node.values():
                self._collect_cdiv_locals(value, names)
        elif isinstance(node, list):
            for value in node:
                self._collect_cdiv_locals(value, names)

    def _list_expr(self, node: dict, scope: _Scope, where: str, expected: str | None) -> _E:
        ty = self._list_type(node, scope, expected)
        elem_ty = _list_elem(ty)
        # The element width has to be lowerable into an 8-byte slot: a `Float`
        # element (or a Float-carrying compound) has no value representation
        # here and would emit an `f64.const` into an i64 slot — invalid wasm.
        # This is the same refusal `_check_type` applies to a declared type;
        # a positional literal never carries one, so recurse it here too.
        self._check_type(elem_ty, f"{where}: list element")
        items = node.get("items") or []
        # A list of allocated elements (records, nested lists, …) needs a
        # deeper scratch per element so an element's construction cannot
        # overwrite this list's base pointer — acquire before lowering them.
        tmp = self._acquire_tmp()
        try:
            values = [self._expr(item, scope, where, elem_ty) for item in items]
            for value in values:
                if _is_unit_type(value.ty):
                    raise EmitError(f"{where}: list element is void")
            # [u32 count][pad][slot0]… — the count keeps its canonical-ABI
            # width, the elements are one 8-byte slot each
            lines = [
                f"(call $alloc (i32.const {_SLOT * (len(values) + 1)}))",
                f"(local.set ${tmp})",
                f"(i32.store (local.get ${tmp}) (i32.const {len(values)}))",
            ]
            for position, value in enumerate(values):
                offset = _SLOT + _SLOT * position
                address = f"(i32.add (local.get ${tmp}) (i32.const {offset}))"
                lines.append(self._slot_store(address, value.wat, value.ty))
            lines.append(f"(local.get ${tmp})")
        finally:
            self._release_tmp()
        return _E("\n      ".join(lines), ty)

    def _interp_expr(self, node: dict, scope: _Scope, where: str) -> _E:
        parts = node.get("parts") or []
        rendered: list[str] = []
        for kind, value in parts:
            if kind == "text":
                rendered.append(self._str_ptr(str(value)))
            else:  # ["expr", ir_node]
                piece = self._expr(value, scope, where)
                if piece.ty == "Str":
                    rendered.append(piece.wat)
                elif piece.ty == "Int":
                    rendered.append(f"{piece.wat}\n      (call $int_to_str)")
                elif piece.ty == "Float":
                    # Canonical Float -> Str (ECMAScript Number::toString) for
                    # the subset this tier renders exactly: NaN, +/-Infinity,
                    # and every integer-valued finite float with |x| < 2^63.
                    # Non-integer floats and |x| >= 2^63 (e.g. 1e21, which the
                    # ES form spells in exponent notation) still trap inside
                    # `$f64_to_str` — the documented, narrowed fence
                    # (docs/strings.md §"Remaining wasm WAT work").
                    rendered.append(f"{piece.wat}\n      (call $f64_to_str)")
                else:
                    raise EmitError(
                        f"{where}: a `${{…}}` template interpolates Str, Int or Float on "
                        f"this tier, got {piece.ty!r}"
                    )
        if not rendered:
            return _E(self._str_ptr(""), "Str")
        if len(rendered) == 1:
            return _E(rendered[0], "Str")
        # item 432(d): a k-part template is ONE concat, not a k-1 deep pairwise
        # chain. The chain allocated k-1 buffers and recopied the whole growing
        # prefix at every step, so its byte cost was quadratic in the arity;
        # `$str_concat<k>` sums the k lengths once, allocates once and does one
        # `memory.copy` per part. Two parts already are that, so k=2 keeps
        # calling `$str_concat` and every existing two-part golden is unmoved.
        helper = "$str_concat" if len(rendered) == 2 else f"$str_concat{len(rendered)}"
        wat = "\n      ".join(rendered) + f"\n      (call {helper})"
        return _E(wat, "Str")

    # -- statements + function emission --------------------------------------

    def _collect_arrow_locals(self, node: Any, acc: set[str]) -> None:
        """Assign each arrow a stable id and reserve its per-call param locals
        and per-capture snapshot locals (arrows sit in expression position, so
        _collect_locals doesn't reach them)."""
        if isinstance(node, dict):
            if node.get("kind") == "arrow":
                self._arrow_counter += 1
                node["_aid"] = self._arrow_counter
                aid = node["_aid"]
                for p in node.get("params") or []:
                    acc.add(f"ap_{_ident(p, 'arrow param')}_{aid}")
                for c in node.get("captures") or []:
                    acc.add(f"cap_{_ident(c, 'arrow capture')}_{aid}")
            for value in node.values():
                self._collect_arrow_locals(value, acc)
        elif isinstance(node, list):
            for value in node:
                self._collect_arrow_locals(value, acc)

    def _collect_locals(self, stmts: list, acc: set[str]) -> None:
        for stmt in stmts or []:
            step = stmt.get("step")
            if step in ("let", "assign"):
                value = stmt.get("value")
                # `let f = <arrow>` binds no runtime value (inlined at calls)
                if step == "let" and isinstance(value, dict) and value.get("kind") == "arrow":
                    continue
                acc.add(_ident(stmt.get("name"), "local"))
            elif step == "if":
                self._collect_locals(stmt.get("then") or [], acc)
                self._collect_locals(stmt.get("else") or [], acc)
            elif step == "while":
                self._collect_locals(stmt.get("body") or [], acc)
            elif step == "for":
                acc.add(_ident(stmt.get("bind"), "loop bind"))
                self._loop_counter += 1
                stmt["_lid"] = self._loop_counter
                # ptr / count / index scratch locals for this loop
                self._for_temps += [f"for_ptr_{self._loop_counter}",
                                    f"for_cnt_{self._loop_counter}",
                                    f"for_idx_{self._loop_counter}"]
                self._collect_locals(stmt.get("body") or [], acc)

    # item 379 (docs/design/379-break-continue.md).
    _LOOP_REGISTERING_STEPS = frozenset({
        "effect", "let-effect", "emit", "timer", "approval", "spawn",
    })

    def _loop_control_targets(self, stmts: list, kinds: frozenset) -> bool:
        """True when a step whose kind is in `kinds` (`break` and/or `continue`)
        appears in `stmts` targeting the loop these are the body of — at any
        statement depth, but not inside a nested `while`/`for`, which captures
        its own control flow. Used both to decide whether a loop needs named
        labels and (with `{"break"}`) to judge `while (true)` divergence."""
        for stmt in stmts or []:
            k = stmt.get("step")
            if k in kinds:
                return True
            if k == "if":
                if (self._loop_control_targets(stmt.get("then") or [], kinds)
                        or self._loop_control_targets(stmt.get("else") or [], kinds)):
                    return True
        return False

    def _guard_frame_neutral_loop(self, body, where: str) -> None:
        for child in body or []:
            if isinstance(child, dict) and child.get("step") in self._LOOP_REGISTERING_STEPS:
                raise EmitError(
                    f"{where}: frame-neutral loop invariant: a `{child['step']}` "
                    "step inside a while/for body "
                    "(docs/design/379-break-continue.md)")

    def _flow_empty_list(self, name: str, rest: list, scope: _Scope,
                         expected_return: str | None) -> str | None:
        """The `List[T]` an unannotated `let xs = []` is used as, read off what
        the rest of its block does with it (the evidence the checker's
        unification used, and what the Go tier reads too): the first
        `xs = xs.push(e)` / `xs = xs.concat(l)` fixes `T` from `e` / `l`; a
        `return xs` takes the declared return type. A wasm list slot is
        uniform, so the element type never changes the code, only which
        helpers and field reads the later uses lower to. Returns None when the
        block gives no evidence, or conflicting evidence (the caller then keeps
        the named refusal).

        Inference runs over a scratch scope that follows the block's own
        bindings and nested blocks, so a pushed value that mentions a loop
        variable or a `let` declared after `xs` types as it will at emit time.
        """
        def infer(node: Any, sc: _Scope) -> str | None:
            try:
                return self._infer_type(node, sc)
            except EmitError:
                return None

        def is_name(node: Any) -> bool:
            return (isinstance(node, dict) and node.get("kind") == "var"
                    and node.get("name") == name)

        found: list[str] = []

        def walk(stmts: list, sc: _Scope) -> None:
            for st in stmts or []:
                step = st.get("step")
                value = st.get("value")
                if step == "assign" and st.get("name") == name \
                        and isinstance(value, dict) \
                        and value.get("kind") == "builtin" \
                        and is_name(value.get("target")):
                    method, vargs = value.get("method"), value.get("args") or []
                    if method == "push" and vargs:
                        elem = infer(vargs[0], sc)
                        if elem is not None and not _is_unit_type(elem):
                            found.append(f"List[{elem}]")
                    elif method == "concat" and vargs:
                        other = infer(vargs[0], sc)
                        if _is_list_type(other):
                            found.append(other)
                elif step == "assign" and st.get("name") == name and is_name(value):
                    continue
                elif step == "return" and is_name(st.get("expr")):
                    if _is_list_type(expected_return):
                        found.append(expected_return)
                elif step in ("let", "assign") and isinstance(st.get("name"), str):
                    if step == "let" and isinstance(value, dict) \
                            and value.get("kind") == "arrow":
                        continue
                    if st["name"] != name:
                        ty = infer(value, sc)
                        if ty is not None and not _is_unit_type(ty):
                            sc.types[st["name"]] = ty
                            sc.slots[st["name"]] = f"(local.get $l_{st['name']})"
                elif step in ("if", "while"):
                    for key in ("then", "else", "body"):
                        walk(st.get(key) or [], _Scope(dict(sc.slots), dict(sc.types)))
                elif step == "for":
                    iter_ty = infer(st.get("iterable"), sc)
                    inner = _Scope(dict(sc.slots), dict(sc.types))
                    if _is_list_type(iter_ty) and isinstance(st.get("bind"), str):
                        inner.types[st["bind"]] = _list_elem(iter_ty)
                        inner.slots[st["bind"]] = f"(local.get $l_{st['bind']})"
                    walk(st.get("body") or [], inner)

        walk(rest, _Scope(dict(scope.slots), dict(scope.types)))
        # Every use must agree: a program whose pushes disagree (the checker is
        # lax about it) keeps the named refusal rather than emitting a list the
        # wasm validator rejects.
        return found[0] if found and all(t == found[0] for t in found) else None

    def _emit_stmts(self, stmts: list, scope: _Scope, where: str, expected_return: str | None) -> list[str]:
        out: list[str] = []
        stmts = stmts or []
        for position, stmt in enumerate(stmts):
            step = stmt.get("step")
            if step in ("let", "assign"):
                name = _ident(stmt.get("name"), f"{where}: binding")
                value_node = stmt.get("value")
                # `let f = <arrow>`: not a runtime value on this tier — register
                # it for inlining and snapshot its mutable captures by value.
                if step == "let" and isinstance(value_node, dict) and value_node.get("kind") == "arrow":
                    self._arrows[name] = value_node
                    aid = value_node.get("_aid")
                    for c in value_node.get("captures") or []:
                        capture = _ident(c, "capture")
                        self._declare_local(f"cap_{c}_{aid}",
                                            scope.types.get(capture), where)
                        out.append(f"(local.get $l_{capture})")
                        out.append(f"(local.set $cap_{c}_{aid})")
                    continue
                if step == "let":
                    if _is_untyped_empty_list(value_node):
                        flowed = self._flow_empty_list(
                            name, stmts[position + 1:], scope, expected_return)
                        if flowed is not None:
                            self._flowed_lists[id(value_node)] = flowed
                    value_ty = self._infer_type(stmt.get("value"), scope)
                else:
                    if name not in scope.types:
                        raise EmitError(f"{where}: assignment to undeclared {name!r}")
                    value_ty = scope.types[name]
                if _is_unit_type(value_ty):
                    raise EmitError(f"{where}: cannot bind a void expression")
                value = self._expr(stmt.get("value"), scope, where, value_ty)
                # an assignment is typed by its local above, so a call with no
                # result shows only on the lowered value
                if _is_unit_type(value.ty):
                    raise EmitError(f"{where}: cannot bind a void expression")
                self._declare_local(f"l_{name}", value_ty, where)
                out.append(value.wat)
                out.append(f"(local.set $l_{name})")
                scope.slots[name] = f"(local.get $l_{name})"
                scope.types[name] = value_ty
            elif step == "return":
                if stmt.get("expr") is None:
                    if not _is_unit_type(expected_return):
                        raise EmitError(f"{where}: bare return in a typed function")
                    out.append("return")
                else:
                    wanted = (self._discarded_type(stmt.get("expr"))
                              if _is_unit_type(expected_return) else None)
                    value = self._expr(stmt.get("expr"), scope, where, wanted or expected_return)
                    if _is_unit_type(value.ty) and not _is_unit_type(expected_return):
                        raise EmitError(f"{where}: void expression returned from a typed function")
                    # a call with no result still runs before the `return`
                    out.append(value.wat)
                    out.append("return")
            elif step == "if":
                cond = self._expr(stmt.get("cond"), scope, where, "Bool")
                then_scope = _Scope(dict(scope.slots), dict(scope.types))
                else_scope = _Scope(dict(scope.slots), dict(scope.types))
                then_lines = self._emit_stmts(stmt.get("then") or [], then_scope, where, expected_return)
                else_lines = self._emit_stmts(stmt.get("else") or [], else_scope, where, expected_return) if stmt.get("else") else []
                out.append(cond.wat)
                out.append("(if")
                out.append("  (then")
                out.extend("    " + line for line in then_lines)
                out.append("  )")
                if else_lines:
                    out.append("  (else")
                    out.extend("    " + line for line in else_lines)
                    out.append("  )")
                out.append(")")
            elif step == "expr":
                value = self._expr(stmt.get("expr"), scope, where,
                                   self._discarded_type(stmt.get("expr")))
                out.append(value.wat)
                if not _is_unit_type(value.ty):
                    out.append("(drop)")
            elif step == "assert":
                value = self._expr(stmt.get("expr"), scope, where, "Bool")
                out.append(value.wat)
                out.append("(i32.eqz)")
                out.append("(if (then unreachable))")
            elif step == "while":
                self._guard_frame_neutral_loop(stmt.get("body"), where)
                cond = self._expr(stmt.get("cond"), scope, where, "Bool")
                body_scope = _Scope(dict(scope.slots), dict(scope.types))
                body = stmt.get("body") or []
                # wasm has no native break/continue: a loop that carries either
                # gets NAMED labels so a `br` resolves regardless of how many
                # `if` labels it sits under (anonymous depth arithmetic would
                # break under nesting). A loop with neither keeps the original
                # anonymous skeleton, so every existing golden stays byte-stable.
                if self._loop_control_targets(body, frozenset({"break", "continue"})):
                    self._brk_labels += 1
                    n = self._brk_labels
                    brk, top = f"$revl_brk_{n}", f"$revl_top_{n}"
                    self._loop_label_stack.append(("while", brk, top, None))
                    body_lines = self._emit_stmts(body, body_scope, where, expected_return)
                    self._loop_label_stack.pop()
                    out.append(f"(block {brk}")
                    out.append(f"  (loop {top}")
                    out.append("    " + cond.wat)
                    out.append("    (i32.eqz)")
                    out.append(f"    (br_if {brk})")
                    out.extend("    " + line for line in body_lines)
                    out.append(f"    (br {top})")
                    out.append("  )")
                    out.append(")")
                else:
                    body_lines = self._emit_stmts(body, body_scope, where, expected_return)
                    out.append("(block")
                    out.append("  (loop")
                    out.append("    " + cond.wat)
                    out.append("    (i32.eqz)")
                    out.append("    (br_if 1)")
                    out.extend("    " + line for line in body_lines)
                    out.append("    (br 0)")
                    out.append("  )")
                    out.append(")")
            elif step == "for":
                out.extend(self._emit_for(stmt, scope, where, expected_return))
            elif step == "break":
                if not self._loop_label_stack:
                    raise EmitError(f"{where}: `break` outside a loop")
                out.append(f"(br {self._loop_label_stack[-1][1]})")
            elif step == "continue":
                if not self._loop_label_stack:
                    raise EmitError(f"{where}: `continue` outside a loop")
                kind, _brk, top, cnt = self._loop_label_stack[-1]
                # `while` re-tests at the loop head; `for` must fall out of the
                # inner `$revl_cnt` block so the increment after it still runs.
                out.append(f"(br {cnt if kind == 'for' else top})")
            else:
                raise EmitError(f"{where}: unsupported v3 statement step {step!r}")
        return out

    def _diverges(self, stmts: list) -> bool:
        """Does this statement list return/trap on every path (never falling
        through to its end)? Only the *last* statement can carry the whole
        list, so it decides: a `return` diverges; an `if` diverges when it has
        an `else` and both arms diverge; a `while (true)` diverges iff its body
        has no reachable `break` that targets it. Everything else may fall
        through.

        wasm's validator does no such flow analysis: an `if/else` with no result
        type is always a fallthrough point to it, even when both arms `return`.
        A non-unit function whose body ends in a diverging control structure
        therefore reaches its end with an unsatisfied result unless a trailing
        `unreachable` (stack-polymorphic) closes it — see `_emit_function`.

        This mirrors the frontend `_definitely_returns` (src/revl/lower.py),
        which the checker uses to accept a declared-return fn ending in
        `while (true)`; if the two disagreed, that fn would type-check yet emit
        wasm wasmtime rejects (bug 398 / C4, docs/design/379-break-continue.md).
        """
        if not stmts:
            return False
        last = stmts[-1]
        step = last.get("step")
        if step == "return":
            return True
        if step == "if":
            else_branch = last.get("else")
            return bool(else_branch) and self._diverges(last.get("then") or []) \
                and self._diverges(else_branch)
        if step == "while":
            cond = last.get("cond")
            if isinstance(cond, dict) and cond.get("kind") == "lit" and cond.get("value") is True:
                # `while (true)` never exits, so it diverges — UNLESS a reachable
                # `break` can leave it (a `continue` cannot; it re-enters the
                # loop). A break-bearing `while (true)` may fall through.
                return not self._loop_control_targets(last.get("body") or [], frozenset({"break"}))
        return False

    def _emit_for(self, stmt: dict, scope: _Scope, where: str, expected_return: str | None) -> list[str]:
        """`for (x of xs)` over a list `[u32 count][pad][slot0]…` in memory.

        The cursor locals stay i32: `$for_ptr` is an address and `$for_cnt` /
        `$for_idx` are the stored count and a slot index, none of which is an
        `Int` value the program can observe.
        """
        n = stmt.get("_lid")
        iter_ty = self._infer_type(stmt.get("iterable"), scope)
        if not _is_list_type(iter_ty):
            raise EmitError(f"{where}: `for … of` iterates a List, got {iter_ty!r}")
        self._guard_frame_neutral_loop(stmt.get("body"), where)
        elem_ty = _list_elem(iter_ty)
        bind = _ident(stmt.get("bind"), f"{where}: loop bind")
        self._declare_local(f"l_{bind}", elem_ty, where)
        it = self._expr(stmt.get("iterable"), scope, where, iter_ty)
        body_scope = _Scope(dict(scope.slots), dict(scope.types))
        body_scope.slots[stmt.get("bind")] = f"(local.get $l_{bind})"
        body_scope.types[stmt.get("bind")] = elem_ty
        body = stmt.get("body") or []
        ptr, cnt, idx = f"$for_ptr_{n}", f"$for_cnt_{n}", f"$for_idx_{n}"
        element = self._slot_load(
            f"(i32.add (local.get {ptr}) "
            f"(i32.add (i32.const {_SLOT}) "
            f"(i32.mul (local.get {idx}) (i32.const {_SLOT}))))",
            elem_ty)
        prologue = [
            it.wat, f"(local.set {ptr})",
            f"(i32.load (local.get {ptr}))", f"(local.set {cnt})",
            "(i32.const 0)", f"(local.set {idx})",
        ]
        if self._loop_control_targets(body, frozenset({"break", "continue"})):
            # A loop carrying break/continue gets named labels. `continue` must
            # NOT branch to the loop head (that would skip the `idx += 1` after
            # the body and spin forever), so the body is wrapped in an inner
            # `$revl_cnt` block with the increment emitted after it: `continue`
            # is `(br $revl_cnt)`, which falls out of that block INTO the
            # increment; `break` is `(br $revl_brk)`.
            self._brk_labels += 1
            ln = self._brk_labels
            brk, top, cntl = f"$revl_brk_{ln}", f"$revl_top_{ln}", f"$revl_cnt_{ln}"
            self._loop_label_stack.append(("for", brk, top, cntl))
            body_lines = self._emit_stmts(body, body_scope, where, expected_return)
            self._loop_label_stack.pop()
            out = prologue + [
                f"(block {brk}",
                f"  (loop {top}",
                f"    (i32.ge_s (local.get {idx}) (local.get {cnt}))",
                f"    (br_if {brk})",
                f"    {element}",
                f"    (local.set $l_{bind})",
                f"    (block {cntl}",
            ]
            out.extend("      " + line for line in body_lines)
            out.extend([
                "    )",
                f"    (local.set {idx} (i32.add (local.get {idx}) (i32.const 1)))",
                f"    (br {top})",
                "  )",
                ")",
            ])
            return out
        body_lines = self._emit_stmts(body, body_scope, where, expected_return)
        out = prologue + [
            "(block",
            "  (loop",
            f"    (i32.ge_s (local.get {idx}) (local.get {cnt}))",
            "    (br_if 1)",
            f"    {element}",
            f"    (local.set $l_{bind})",
        ]
        out.extend("    " + line for line in body_lines)
        out.extend([
            f"    (local.set {idx} (i32.add (local.get {idx}) (i32.const 1)))",
            "    (br 0)",
            "  )",
            ")",
        ])
        return out

    def _fresh_tmp(self, taken: set[str]) -> str:
        base = "__revl_tmp"
        candidate = base
        counter = 1
        while candidate in taken:
            candidate = f"{base}_{counter}"
            counter += 1
        return candidate

    def _emit_function(self, fn: dict, *, test_mode: bool = False,
                       export: bool = True) -> str:
        """Lower one v3 function (or, with *test_mode*, one `test` block).

        A test lowers as an exported zero-arg function returning Bool (i32):
        reaching the end means every `assert` held, so the tail is
        `(i32.const 1)`; a failed `assert` traps (`unreachable`, the existing
        statement lowering) before that point — wasmtime surfaces the trap as
        a nonzero exit, which is the host-side runner's failure signal.
        """
        name = _ident(fn.get("name"), "function name")
        where = name
        scope = _Scope({}, {})
        # A local's *width* is only known once its binding has been lowered, so
        # the declarations are collected by name here and rendered after the
        # body (`_declare_local` / `_local_decl`). Params and the result come
        # from the signature and are known up front.
        signature: list[str] = []
        local_names_in_order: list[str] = []
        for param in fn.get("params") or []:
            pname = _ident(param.get("name"), f"{where}: parameter")
            ptype = param.get("type")
            self._check_type(ptype, f"{where}: parameter {pname}")
            if not _is_unit_type(ptype):
                signature.append(f"(param $p_{pname} {_wasm_ty(ptype)})")
            scope.slots[pname] = f"(local.get $p_{pname})"
            scope.types[pname] = ptype
        return_ty = fn.get("returns")
        self._check_type(return_ty, f"{where}: return")
        if not _is_unit_type(return_ty):
            signature.append(f"(result {_wasm_ty(return_ty)})")

        local_names: set[str] = set()
        self._loop_counter = 0
        # item 379: fresh per function so label ids are deterministic per body.
        self._brk_labels = 0
        self._loop_label_stack: list[tuple] = []
        self._for_temps: list[str] = []
        self._arrows: dict = {}
        self._arrow_counter = 0
        # `{id(list literal node): List[T]}` for an unannotated empty list typed
        # from its block's later uses (`_flow_empty_list`).
        self._flowed_lists: dict[int, str] = {}
        self._local_types = {}
        self._collect_locals(fn.get("body") or [], local_names)
        for lname in sorted(local_names):
            if lname not in scope.types:
                local_names_in_order.append(f"l_{lname}")
                scope.slots[lname] = f"(local.get $l_{lname})"
                scope.types[lname] = None
        # match binds + one scratch pointer per match (match is in expression
        # position, so _collect_locals doesn't reach it)
        self._match_counter = 0
        self._cdiv_counter = 0
        match_binds: set[str] = set()
        match_scruts: set[str] = set()
        self._collect_match_locals(fn.get("body") or [], match_binds, match_scruts)
        for bname in sorted(match_binds):
            if bname not in local_names:
                local_names_in_order.append(f"l_{bname}")
        cdiv_locals: list[str] = []
        self._collect_cdiv_locals(fn.get("body") or [], cdiv_locals)
        local_names_in_order.extend(cdiv_locals)
        for sname in sorted(match_scruts):
            local_names_in_order.append(sname)
        for tname in self._for_temps:
            local_names_in_order.append(tname)
        # arrow param + capture-snapshot locals (arrows are inlined at calls)
        arrow_locals: set[str] = set()
        self._collect_arrow_locals(fn.get("body") or [], arrow_locals)
        for aname in sorted(arrow_locals):
            local_names_in_order.append(aname)
        tmp = self._fresh_tmp(set(scope.types) | local_names | match_scruts
                              | set(self._for_temps) | arrow_locals)
        self._tmp = tmp
        local_names_in_order.append(tmp)
        self._reset_tmp_pool()

        body_lines = self._emit_stmts(fn.get("body") or [], scope, where, return_ty)
        # A non-unit body that returns on all paths through a trailing diverging
        # `if/else` (or nested such) leaves wasm's validator seeing a fallthrough
        # past the result-less `if`, with the function result unsatisfied ("type
        # mismatch: expected …, nothing on stack"). A bare trailing `return`
        # already puts wasm in its stack-polymorphic unreachable state, so it
        # needs nothing; only a diverging control structure does. Close it with
        # a trailing, stack-polymorphic `unreachable`.
        body_stmts = fn.get("body") or []
        if (not test_mode and body_lines and not _is_unit_type(return_ty)
                and body_stmts and body_stmts[-1].get("step") != "return"
                and self._diverges(body_stmts)):
            body_lines.append("unreachable")
        # deeper scratch pointers minted for nested allocations (see
        # `_acquire_tmp`); wasm requires every local declared in the header
        for extra in sorted(self._tmp_extra):
            local_names_in_order.append(extra)
        decls = signature + [self._local_decl(n).lstrip() for n in local_names_in_order]
        if test_mode:
            body = "\n    ".join(body_lines + ["(i32.const 1)"])
        elif body_lines:
            body = "\n    ".join(body_lines)
        elif not _is_unit_type(return_ty):
            body = "unreachable"
        else:
            body = "nop"
        # the `$name` identifier lets one v3 function call another
        # (`call $name`); without it intra-module calls fail to resolve
        exported = f' (export "{name}")' if export else ""
        header = f'(func {_uid("fn", name)}{exported} {" ".join(decls)}'.rstrip()
        return f"  {header}\n    {body})"

    def emit(self) -> str:
        self._collect_string_literals()
        lines = [
            ";; Generated by the revl cordis-wasm backend (ir_version 3) — do not edit.",
            ";; pure functions + documented type layouts; Int is i64 (values), addresses",
            ";; are i32; Str/List/record values use canonical-ABI-shaped linear memory",
            ";; (u32 length/count prefix, then one 8-byte slot per field/element)",
            "(module",
            '  (memory (export "memory") 1)',
        ]
        for offset, data in self.data_segments:
            lines.append(f'  (data (i32.const {offset}) "{_wat_bytes(data)}")')
        lines.append(f"  (global $__hp (mut i32) (i32.const {self.heap_start}))")
        # Bodies are rendered first so the helper preamble can be decided from
        # what they actually reference: `$f64_to_str` is pulled in only when a
        # Float is really rendered, keeping the `functions` golden and every
        # other Float-free module byte-identical. Rendering order (functions,
        # then externs, then tests) is unchanged, so the emitted text is too.
        fn_blocks = [self._emit_function(fn) for fn in self.functions]
        extern_blocks = list(self._extern_funcs())
        # Each `test` block lowers to an exported zero-arg function returning
        # Bool: 1 = every assert held; a failed assert traps before the tail
        # (`src/revl/test.py run_wasm` invokes these via wasmtime). Lifecycle
        # tests never reach here — `_refuse_lifecycle_tests` rejects them by
        # name at the top of `emit`.
        fn_names = {fn.get("name") for fn in self.functions}
        test_blocks: list[str] = []
        for (tname, export), test in zip(test_export_names(self.tests), self.tests):
            if export in fn_names:
                raise EmitError(
                    f"test {tname!r} would export wasm function {export!r}, "
                    f"which collides with a declared function of the same "
                    f"name — rename one of them"
                )
            test_blocks.append(self._emit_function(
                {"name": export, "params": [], "returns": "Bool",
                 "body": test.get("body") or []},
                test_mode=True))
        all_blocks = fn_blocks + extern_blocks + test_blocks
        uses_f64 = any("$f64_to_str" in block for block in all_blocks)
        uses_f64_mod = any("$f64_mod" in block for block in all_blocks)
        # The reader builtins ($str_split/$str_join/$str_index_of) follow the
        # same demand-driven rule as $f64_to_str: pulled in only when a body
        # actually calls one, so every split/join/indexOf-free module stays
        # byte-identical to before.
        uses_index_of = any("$str_index_of" in block for block in all_blocks)
        uses_str_cmp = any("$str_cmp" in block for block in all_blocks)
        uses_list_index_of_str = any("$list_index_of_str" in block
                                     for block in all_blocks)
        uses_list_index_of_slot = any("$list_index_of_slot" in block
                                      for block in all_blocks)
        # `indexOf(v, from)` (issue #3512), the same demand rule.
        index_from_helpers = [
            helper for token, helper in (
                ("$str_index_from", self._helper_str_index_from),
                ("$list_index_from_str", self._helper_list_index_from_str),
                ("$list_index_from_slot", self._helper_list_index_from_slot))
            if any(token in block for block in all_blocks)]
        uses_split = any("$str_split" in block for block in all_blocks)
        uses_join = any("$str_join" in block for block in all_blocks)
        uses_code_point = any("$str_of_code_point" in block
                              for block in all_blocks)
        uses_char_class = any("$str_char_class" in block
                              for block in all_blocks)

        # tests call the same helpers their functions do ($str_eq, $alloc_str,
        # …), so a document whose bodies are all `test` blocks still needs them
        if self.functions or self.tests:
            lines.extend(self._helper_funcs())
            if uses_f64:
                lines.append(self._helper_f64_to_str())
            if uses_f64_mod:
                lines.append(self._helper_f64_mod())
            if uses_index_of:
                lines.append(self._helper_str_index_of())
            if uses_str_cmp:
                lines.append(self._helper_str_cmp())
            if uses_list_index_of_str:
                lines.append(self._helper_list_index_of_str())
            if uses_list_index_of_slot:
                lines.append(self._helper_list_index_of_slot())
            for helper in index_from_helpers:
                lines.append(helper())
            if uses_split:
                lines.append(self._helper_str_split())
            if uses_join:
                lines.append(self._helper_str_join())
            if uses_code_point:
                lines.append(self._helper_str_of_code_point())
            if uses_char_class:
                lines.append(self._helper_str_char_class())
            # item 432(d): one `$str_concat<k>` per template arity actually
            # rendered, on the same demand-driven rule as the readers above.
            for k in _concat_arities("\n".join(all_blocks)):
                lines.append(self._helper_str_concat_n(k))
        lines.extend(self._type_comments())
        unsupported = self._unsupported_comments()
        if unsupported:
            lines.extend(unsupported)
        if self.functions:
            lines.append("")
        for block in fn_blocks:
            lines.append(block)
            lines.append("")
        for block in extern_blocks:
            lines.append(block)
            lines.append("")
        for block in test_blocks:
            lines.append(block)
            lines.append("")
        lines.append(")")
        module = "\n".join(lines) + "\n"
        refuse_duplicate_exports(module, {fn.get("name") for fn in self.functions})
        return module


def _peer_keys(components: list) -> frozenset:
    """Every key a component of this composition provides (issue #1601)."""
    return frozenset(key for c in components for key in (c.get("provides") or {}))


def _emit_v1(ir: dict, record: bool = False) -> dict[str, str]:
    """Lower a v1/v2 component document to WAT modules, one per component.

    v2 components carry ``isolate``/``intercept``; they are lowered to
    realm-qualified import/export namespaces plus documented custom sections
    (see ``_ComponentEmitter._realm_sections``).
    """
    version = ir.get("ir_version")
    if version not in (1, 2):
        raise EmitError(f"unsupported ir_version {version!r} (expected 1 or 2)")
    services = ir.get("services") or {}
    components = ir.get("components") or []
    if not components:
        raise EmitError("IR document has no components")
    out: dict[str, str] = {}
    for component in components:
        emitter = _ComponentEmitter(
            component, services, ir_version=version,
            types=ir.get("types"), functions=ir.get("functions"),
            externs=ir.get("externs"), record=record,
            peer_keys=_peer_keys(components))
        if emitter.name in out:
            raise EmitError(f"duplicate component name {emitter.name!r}")
        out[emitter.name] = emitter.emit()
    return out

def _emit_v3(ir: dict, record: bool = False) -> dict[str, str]:
    """Lower an IR v3 document.

    Components (when present) use the v1 component lowering; types and pure
    functions are emitted as a standalone `functions` module with documented
    record/variant layouts and exported wasm functions. Each `test` block is
    lowered to an exported zero-arg function returning Bool (`revl_test_*`,
    true = pass, failed asserts trap) so the host-side runner can invoke them;
    externs remain documented as unsupported in that module rather than
    rejected wholesale.
    """
    services = ir.get("services") or {}
    components = ir.get("components") or []
    types = ir.get("types") or {}
    functions = ir.get("functions") or []
    externs = ir.get("externs") or []
    tests = ir.get("tests") or []
    if not components and not types and not functions and not externs and not tests:
        raise EmitError("IR document has no components, types, functions, externs, or tests")

    # Every component's declared config shape, so a `spawn <Target>` resolves
    # the target's config field order; and the set of spawn targets (templates),
    # read off the manifest, so a template may carry a config block.
    spawn_targets = {
        _ident(c.get("name"), "component name"): [
            (_ident(f.get("name"), "config field"), f.get("type"))
            for f in c.get("config") or []
        ]
        for c in components
    }
    templates = set((ir.get("manifest") or {}).get("templates") or [])

    out: dict[str, str] = {}
    for component in components:
        emitter = _ComponentEmitter(component, services, ir_version=3,
                                    types=types, functions=functions,
                                    externs=externs,
                                    is_template=component.get("name") in templates,
                                    spawn_targets=spawn_targets, record=record,
                                    peer_keys=_peer_keys(components))
        if emitter.name in out:
            raise EmitError(f"duplicate component name {emitter.name!r}")
        out[emitter.name] = emitter.emit()

    if types or functions or externs or tests:
        module_name = "functions"
        if module_name in out:
            raise EmitError(f"duplicate module name {module_name!r}")
        out[module_name] = _V3Emitter(types, functions, externs, tests).emit()
    return out


# ------------------------------------------------------------ typed holes

def _refuse_holes(ir: dict) -> None:
    """A typed hole is an unmet obligation, not code (docs/holes.md).

    Emitting one would put a placeholder into WebAssembly and make wat2wasm the
    thing that complains — in its own vocabulary, about a line revl wrote.
    revl already knows the draft is unfinished, so the refusal belongs
    here, before a single character is emitted.
    """
    found: list = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "hole":
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for section in ("components", "functions", "tests", "externs"):
        walk(ir.get(section))
    if not found:
        return
    where = ", ".join(
        f"{h.get('file') or '?'}:{h.get('line') or '?'} "
        f"(expects `{h.get('type')}`)" for h in found[:3])
    if len(found) > 3:
        where += f", and {len(found) - 3} more"
    raise EmitError(
        f"refusing to emit WebAssembly: this document still has {len(found)} typed "
        f"hole(s) — {where}. A hole type-checks so the surrounding draft can "
        f"be checked, but it has no implementation and there is nothing to "
        f"lower. Fill every hole, then emit (docs/holes.md)."
    )

# A `fault test` is executed by driving a real activation and inspecting the
# runtime's residue afterwards (docs/fault-tests.md).  The wasm tier
# has no such driver, so it is refused loudly instead of being dropped on the
# floor: a silently-missing fault test is a guarantee nobody is checking.
def _refuse_fault_tests(ir) -> None:
    fault_tests = (ir or {}).get("fault_tests") or []
    if not fault_tests:
        return
    names = ", ".join(repr(unit.get("name")) for unit in fault_tests)
    raise EmitError(
        f"fault tests do not lower to the wasm tier ({names}) — `fault test` runs "
        f"on the python reference tier only (docs/fault-tests.md). Compile "
        f"this document with --backend py, or move the fault tests to a "
        f"module that is not emitted for this tier."
    )


def _refuse_skip_tests(ir) -> None:
    """issue #3449 fail-closed guard (PR #4241 review): a test carrying the
    `skip` modifier on a tier whose emitter does not implement it is REFUSED
    by name, never emitted with the modifier dropped. A dropped skip runs the
    body and counts it as passed, which docs/design/dx/1-test-and-assert.md
    #3449 forbids ("a skipped unit is never counted as passed on any tier").
    The py tier implements the modifier (backends/python/emit.py
    `_emit_tests`); the doc-specified wasm mechanism (a `__revl_skip_<n>`
    export the harness calls before the test export, an unconditional skip
    being a unit the harness does not call) is the cross-tier port follow-up.
    Until that lands this tier refuses, naming the tier, the test and the
    reason, so the gate reports TIER_REFUSED and no runner can silently
    execute a skipped body. `lifecycle test` units never reach this emitter
    from the wasm runner (they are stripped before emit and driven by
    backends/wasm/lifecycle.py), so the driver carries the same guard for
    them in src/revl/test.py `_run_wasm_lifecycle`."""
    carrying = [
        (test.get("name"), (test.get("skip") or {}).get("reason"))
        for test in (ir or {}).get("tests") or []
        if test.get("skip")
    ]
    if not carrying:
        return
    named = ", ".join(
        f"test {name!r} (reason: {reason!r})" for name, reason in carrying)
    raise EmitError(
        f"`skip` on {named}: the wasm tier does not implement the skip "
        f"modifier yet, so it refuses the document rather than run a skipped "
        f"test's body and count it as passed "
        f"(docs/design/dx/1-test-and-assert.md #3449). Run it on the py tier, "
        f"or drop the `skip` modifier for this tier."
    )


def _refuse_lifecycle_tests(tests: list) -> None:
    """`lifecycle test` blocks (syntax-2.0 §7.1) are reference-tier only.

    A lifecycle test is not a pure test unit: it loads components into a live
    context, calls through provision keys, unloads them, and asserts
    residue-freedom by reading the *host runtime's* introspection (R1/R4,
    docs/backend-ir.md). That driver exists only in the cordis-py emitter.
    Refuse by name — a construct that is silently dropped by one renderer and
    present in another is this project's recurring bug class.
    """
    for test in tests or []:
        if test.get("lifecycle"):
            raise EmitError(
                f"lifecycle test {test.get('name')!r} is not lowerable on the {'wasm'} tier: "
                "it drives a live composition (load/call/unload) and asserts R4 "
                "residue-freedom through the host runtime's introspection, which only the "
                "reference tier implements — run it with `revl test --backend py` "
                "(docs/syntax-2.0.md §7.1)"
            )


def _refuse_deferred_emissions(ir: dict) -> None:
    """Roadmap 245 Decision 2 tier gate: a CALL to a `deferred` emission needs a
    session-owner runtime (the deferral queue and the commit verb) this tier does
    not have yet, so refuse it at emit time — surfaced through EmitError, this
    tier's existing "never silent degradation" refusal channel. The reachability
    check and the single canonical wording live in `revl.session_commit`, shared
    by all five ownerless tiers so six backends do not invent six messages; a
    declared-but-never-called deferred extern emits cleanly (call-site keyed)."""
    try:
        from revl.errors import RevlError
        from revl.session_commit import (
            refuse_approval_on_ownerless_tier,
            refuse_deferred_on_ownerless_tier,
        )
    except ModuleNotFoundError:  # standalone `python3 emit.py` — put src/ on the path
        import pathlib
        import sys as _sys
        src = pathlib.Path(__file__).resolve().parents[2] / "src"
        if src.is_dir() and str(src) not in _sys.path:
            _sys.path.insert(0, str(src))
        from revl.errors import RevlError
        from revl.session_commit import (
            refuse_approval_on_ownerless_tier,
            refuse_deferred_on_ownerless_tier,
        )
    try:
        refuse_deferred_on_ownerless_tier(ir, "wasm")
        refuse_approval_on_ownerless_tier(ir, "wasm")
    except RevlError as exc:
        raise EmitError(exc.message) from None
def _refuse_validated_emissions(ir: dict) -> None:
    """Items 257/513 tier gate (issue #1373): a `validated` emission is a CHECKED
    boundary. The crossing validates the completion against the schema derived
    from its return type, builds the declared value from the validated payload,
    raises a typed validation fault when it does not conform, and honours the
    stated decoding grammar and the `retry` budget. This tier has none of that
    seam, and it used to DROP the modifier and both derived keys silently:
    byte-identical output with and without `validated`, no marker, nothing for a
    byte oracle to catch. So it refuses by name instead, through EmitError, this
    tier's existing refusal channel.

    The scan and the single canonical wording live in `revl.validated_boundary`,
    shared by all five tiers so five backends do not invent five messages.
    DECLARATION-keyed, not call-site keyed (`_refuse_deferred_emissions` above is
    the other shape): the tier emits the crossing whether or not this document
    also calls it, so an uncalled declaration still reaches the output as an
    unchecked boundary."""
    try:
        from revl.errors import RevlError
        from revl.validated_boundary import (
            refuse_validated_on_unvalidating_tier,
        )
    except ModuleNotFoundError:  # standalone `python3 emit.py`: put src/ on the path
        import pathlib
        import sys as _sys
        src = pathlib.Path(__file__).resolve().parents[2] / "src"
        if src.is_dir() and str(src) not in _sys.path:
            _sys.path.insert(0, str(src))
        from revl.errors import RevlError
        from revl.validated_boundary import (
            refuse_validated_on_unvalidating_tier,
        )
    try:
        refuse_validated_on_unvalidating_tier(ir, "wasm")
    except RevlError as exc:
        raise EmitError(exc.message) from None


def _refuse_ui_transaction_units(ir: dict) -> None:
    """Item 522 slice 3 (issues #1369, #1979): a computer-use provider method the
    frontend marks as a UI TRANSACTION UNIT is refused by name on this tier.

    The unit is a PER-TRANSACTION scope: the runtime settles a unit's
    compensations at the unit's own boundary. This tier has no such scope — a
    method-time registration (item 324's `$__mw_*`, and the `$__mc_*`
    compensation accumulator added for #1979) is component-instance state drained
    by `deactivate`, i.e. at SESSION granularity — so the unit is not
    representable, and a unit's `compensate` would be registered and drained at a
    boundary the frontend did not compute. Before #1979 the declared form was
    dropped entirely and silently, which is the bug this fix closes; emitting a
    wrong boundary instead would be no better, so the tier refuses by name. The
    hosted tiers model the unit (`backends/typescript/emit.py` gives each
    computer-use method a `uiTransaction` scope), so a hosted backend is the
    answer here, not a silent narrowing.

    FAIL-CLOSED on the frontend, exactly as `backends/python/emit.py`'s
    `_ui_transaction_facts` is: without `revl.ui_transaction` the unit cannot be
    found at all, so a document that declares a computer-use capability is
    refused rather than emitted with no unit. A document that declares none is
    untouched (byte-identically)."""
    roots = {str(cap).split(".", 1)[0]
             for ext in ir.get("externs") or []
             for cap in ext.get("capabilities") or []}
    if not roots & {"ui", "screen"}:
        return
    try:
        from revl import ui_transaction  # noqa: PLC0415
    except Exception as error:  # noqa: BLE001 - frontend absent: fail closed
        raise EmitError(
            "a computer-use extern needs the revl frontend to find its "
            f"transaction unit (item 522), and it is not importable here: {error}"
            " (#1979: this tier cannot scope a compensation to a transaction "
            "unit, so it cannot emit a document that has one without knowing "
            "where the unit ends)") from error
    units = [f"{plan.get('component')}:provide {plan.get('key')}.{plan.get('method')}"
             for plan in ui_transaction.plans(ir)
             if plan.get("key") != "<activation>"]
    if units:
        raise EmitError(
            f"{', '.join(units)}: a provide method that is a UI transaction unit "
            "is not lowerable on the wasm tier — method-time compensation here is "
            "component-instance state drained by `deactivate` (session "
            "granularity), never at the unit boundary the frontend computes "
            "(item 522, issue #1369 item 3); use a hosted backend for a "
            "computer-use method (#1979)")


def _refuse_unscrubbed_secret_referent(ext: dict, where: str) -> None:
    """Issue #1577: refuse an activation-registered witnessed extern whose
    durable-WAL frame could carry a declared secret verbatim.

    The record-mode WAL frame is the one place this tier's host reads module
    memory and writes what it read into a file (`run_harness.py` relays the
    witness Str, `revl.run_wasm` writes it to `$REVL_WAL`). The other tiers
    register every declared secret, and every leaf of a declared container, at
    the door it enters through, and they scrub host text against that registry.
    This tier has no registry and no funnel. So a witnessed extern that takes a
    `Secret[...]` parameter and hands it back, or one leaf of it, as an Ok
    witness the author did not declare confidential put those bytes into the
    WAL file in plaintext. That was measured on the live runtime, for a
    `Secret[List[Str]]` element and for a `Secret[Str]` scalar alike.

    Refused whatever the record mode, because the shape is a property of the
    program and `REVL_WAL` is a property of one run of it. Refused rather than
    scrubbed: the only scrub available here is the emit-time placeholder, and
    imposing it on an undeclared witness would silently make the descriptor
    unreplayable. The author can opt in to it by declaring the witness position
    `Secret[...]` (`secret_witness`), which this check leaves alone."""
    confidential = [] if ext.get("secret_witness") else [
        p.get("name") for p in ext.get("params") or []
        if isinstance(p, dict) and p.get("secret")]
    if confidential:
        raise EmitError(
            f"{where}: witnessed extern `{ext.get('name')}` takes the declared "
            f"confidential parameter `{confidential[0]}` and hands back an Ok "
            f"witness that is not declared confidential. A run that records a "
            f"WAL (REVL_WAL) writes that witness into it verbatim, and the wasm "
            f"tier has no secret registry and no redaction funnel, so a "
            f"`Secret[...]` value or any leaf of it handed back as the witness "
            f"would reach the WAL file in plaintext (issue #1577). Declare the "
            f"witness position confidential (`Result[Secret[W], E]`, or "
            f"`Secret[...]` on the inverse's parameter) so the record frames "
            f"{_REDACTED_SECRET!r}, or use a hosted tier")





_REVL_SYNC_SUFFIX = "_revl_sync"


def _dedup_colour_erased_poly_externs(ir: dict) -> dict:
    """item 388, stage 6: on a colour-erasing tier (go/rust/java/wasm — suspension
    is not a function colour) a caller-decided-colour extern's two clones — `X`
    (async) and `X_revl_sync` (sync) — emit the SAME blocking host function.
    Collapse them to ONE: drop the sync clone and rewrite its call sites to `X`.

    Detected structurally: a `_revl_sync` extern whose origin twin is present with
    identical `bodies`. A poly extern instantiated in only one colour has no twin,
    so it is emitted unchanged under whatever name survived. Non-destructive (the
    shared IR is also emitted by py/ts, which keep both colours), and a no-op that
    returns the IR untouched when no such pair exists (every existing golden is
    byte-identical)."""
    externs = ir.get("externs") or []
    by_name = {e.get("name"): e for e in externs}
    alias: dict = {}
    kept: list = []
    for e in externs:
        name = e.get("name") or ""
        if name.endswith(_REVL_SYNC_SUFFIX):
            origin = name[: -len(_REVL_SYNC_SUFFIX)]
            twin = by_name.get(origin)
            if twin is not None and twin.get("bodies") == e.get("bodies"):
                alias[name] = origin
                continue
        kept.append(e)
    if not alias:
        return ir

    def _rewrite(node):
        if isinstance(node, dict):
            return {k: (alias[v] if k == "name" and isinstance(v, str)
                        and v in alias else _rewrite(v))
                    for k, v in node.items()}
        if isinstance(node, list):
            return [_rewrite(x) for x in node]
        return node

    ir = dict(ir)
    ir["externs"] = kept
    for key in ("components", "functions", "tests", "prop_tests"):
        if key in ir:
            ir[key] = _rewrite(ir[key])
    return ir


# --------------------------------------------------------------------------
# item 432(b): drop the helpers no export can reach
# --------------------------------------------------------------------------
#
# The linear-memory + checked-arithmetic prelude is emitted whenever a module
# needs a memory at all, so an `Int` doubler used to ship the codepoint
# walkers, the list helpers and the string readers it can never call: 27 to 30
# of every 32 to 36 emitted functions were unreachable, and about 85% of the
# module's bytes. Rather than hand-gate two dozen helpers on two dozen tokens
# -- which is the shape that has to be kept in step by hand forever, and which
# cannot see that `$str_cp_slice` is only wanted because `$str_slice` is -- the
# emitted module is swept once at the end: keep every export, keep everything
# an export can reach through `(call $…)`, drop the rest.
#
# That sweep is only sound while a `(call $…)` scan sees EVERY edge of the call
# graph, so the constructs that would put an edge somewhere else are CHECKED
# rather than assumed absent: a function reference (`ref.func`), an indirect
# call, a table or element segment that could hold one, and a start function.
# This tier emits none of them today; if one is ever emitted, the sweep
# declines and the module keeps the whole prelude rather than losing a function
# that something could still reach.

_UNSWEEPABLE = ("ref.func", "call_indirect", "\n  (table", "\n  (elem",
                "\n  (start")
# A WAT identifier is `$` and one or more idchars. The canonical tier names
# helpers with `<`, `>`, `|` and `/` in them (issue #1756), so the sweep reads
# the whole idchar set, not only the characters this file's own names use.
_WAT_ID = r"\$[0-9A-Za-z!#$%&'*+\-./:<=>?@\\^_`|~]+"

# Only an instruction token counts, never a name. A service method named
# `call_indirect` is the export `"provide:s.call_indirect"` and the import
# `$req.s.call_indirect`, and a `fn call_indirect` is `$fn.call_indirect`; each
# used to match the token above and switch the sweep off for the whole module
# (issue #1512). The check reads the module with every string literal, `;;`
# comment and `$` identifier blanked, in one left-to-right pass, so a quote
# inside a comment and a `;;` inside a string are each read as what they are.
_WAT_NAME_OR_COMMENT = re.compile(r'"(?:[^"\\]|\\.)*"|;;[^\n]*|' + _WAT_ID)


def _code_of(wat: str) -> str:
    """`wat` with every string literal, line comment and `$` identifier blanked."""
    return _WAT_NAME_OR_COMMENT.sub(
        lambda m: {'"': '""', "$": "$"}.get(m.group(0)[0], ""), wat)


_FUNC_HEAD = re.compile(r'^\s*\(func\s+(?:(' + _WAT_ID + r')\s*)?(?:\(export\s+"([^"]+)"\))?')
_CALL_EDGE = re.compile(r"\(call\s+(" + _WAT_ID + r")")


def _top_level_funcs(wat: str) -> list[tuple[str | None, str | None, str, str]]:
    """Split a module into its top-level ``(func …)`` forms.

    Returns ``(name, export, text, block)`` per function, by paren matching
    from each top-level ``(func`` -- aware of the `"…"` in an export name and
    of a `;;` comment, either of which can carry an unbalanced paren. ``text``
    is the function itself; ``block`` is the function together with the
    top-level comment lines directly above it, which is the unit to REMOVE, so
    that dropping `$__canon_lower_str` does not leave the paragraph describing
    it stranded over the next function.
    """
    out: list[tuple[str | None, str | None, str, str]] = []
    index, size, previous_end = 0, len(wat), 0
    while True:
        found = wat.find("\n  (func", index)
        if found < 0:
            return out
        start = found + 1
        block_start = start
        while block_start - 1 > previous_end:
            line_start = wat.rfind("\n", 0, block_start - 1) + 1
            if line_start < previous_end or not wat.startswith("  ;;", line_start):
                break
            block_start = line_start
        depth, cursor, in_string = 0, start, False
        while cursor < size:
            char = wat[cursor]
            if in_string:
                if char == "\\":
                    cursor += 2
                    continue
                if char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char == ";" and wat[cursor:cursor + 2] == ";;":
                cursor = wat.find("\n", cursor)
                if cursor < 0:
                    cursor = size
                continue
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    cursor += 1
                    break
            cursor += 1
        text = wat[start:cursor]
        head = _FUNC_HEAD.match(text)
        out.append((head.group(1) if head else None,
                    head.group(2) if head else None, text,
                    wat[block_start:cursor]))
        index = previous_end = cursor


_EXPORT_NAME = re.compile(r'\(export "((?:[^"\\]|\\.)*)"\)')


def refuse_duplicate_exports(wat: str, fn_names: set) -> None:
    """Refuse a module that exports one name twice (issue #1756).

    A pure `fn` is exported under its own name, which is its API on this tier,
    so it cannot be renamed. When that name is one the module already exports
    for itself (`memory`, or a canonical module's `cabi_realloc`), the module
    would not validate. Refused by name, the way a `test` whose export
    collides with a `fn` already is.
    """
    seen: set[str] = set()
    for match in _EXPORT_NAME.finditer(_comments_blanked(wat)):
        name = match.group(1)
        if name in seen:
            who = (f"fn `{name}`" if name in fn_names
                   else f"the export {name!r}")
            raise EmitError(
                f"{who} would export wasm name {name!r}, which this module "
                f"already exports for itself; an export is the function's name "
                f"on this tier, so it cannot be renamed. Rename the fn")
        seen.add(name)


def _comments_blanked(wat: str) -> str:
    """`wat` with each `;;` comment removed and string literals kept, in one
    left-to-right pass, so an export name quoted in a comment is not counted."""
    return _WAT_STRING_OR_COMMENT_ONLY.sub(
        lambda m: m.group(0) if m.group(0).startswith('"') else "", wat)


_WAT_STRING_OR_COMMENT_ONLY = re.compile(r'"(?:[^"\\]|\\.)*"|;;[^\n]*')


def prune_unreachable_funcs(wat: str) -> str:
    """item 432(b): the module with every function no export can reach removed.

    Returns `wat` unchanged when the module carries a construct that could
    reach a function without a `(call $…)` -- see `_UNSWEEPABLE` -- so an
    emitter that grows indirect calls degrades to the old always-everything
    prelude instead of to a broken module.
    """
    code = _code_of(wat)
    if any(token in code for token in _UNSWEEPABLE):
        return wat
    funcs = _top_level_funcs(wat)
    body_of = {name: text for name, _e, text, _b in funcs if name}
    live: set[str] = set()
    # An exported function is a root. So is an exported function with no name
    # of its own (`(func (export "deactivate") …)`), which cannot be removed
    # and whose callees are therefore live too.
    pending = [name for name, export, _t, _b in funcs if export and name]
    for name, export, text, _block in funcs:
        if export and not name:
            pending.extend(_CALL_EDGE.findall(text))
    while pending:
        current = pending.pop()
        if current in live or current not in body_of:
            continue                      # already swept, or an import
        live.add(current)
        pending.extend(_CALL_EDGE.findall(body_of[current]))
    out = wat
    for name, _export, _text, block in funcs:
        if name is not None and name not in live:
            out = out.replace("\n" + block, "", 1)
    return out



def _refuse_codec(ir: dict) -> None:
    """Issue #3611: `decode`/`encode` run on the py and ts tiers. This tier has
    no codec runtime yet, so it refuses by name rather than emit a call to
    nothing (the gate reports it as TIER_REFUSED)."""
    def walk(node):
        if isinstance(node, dict):
            if node.get("kind") in ("decode", "encode") and "type" in node \
                    and "value" in node:
                return node["kind"]
            for value in node.values():
                found = walk(value)
                if found:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = walk(value)
                if found:
                    return found
        return None

    for section in ("functions", "tests", "components"):
        form = walk(ir.get(section) if isinstance(ir, dict) else None)
        if form:
            raise EmitError(
                f"`{form}` is not available on wasm yet: it runs on the py and "
                f"ts tiers (docs/stdlib-json.md)")

def emit(ir: dict, record: bool = False, prune: bool = True) -> dict[str, str]:
    """Lower one IR document to WAT modules (v1 components, v3 types/fns).

    ``record`` (item 322 Slice 2, the wasm durable-WAL channel) is OFF by
    default and gated everywhere it touches emission, so every existing golden
    emits BYTE-IDENTICALLY; only a module emitted with ``record=True`` carries
    the WAL record import (`coeffect:revl:wal.record`) and, at each witnessed
    TRANSACTIONAL registration, the framing call that hands the host the
    discharge-descriptor's runtime values. The wasm sandbox has no direct
    filesystem, so — unlike the go tier, whose emitted code opens ``REVL_WAL``
    and fsyncs directly — the module FRAMES its records out through that host
    import and the driver (:mod:`revl.run_wasm`) DRAINS them into the durable
    host WAL. See ``backends/wasm/scenarios/crashproof``.
    """
    if not isinstance(ir, dict):
        raise EmitError("IR document must be a dict")
    ir = _dedup_colour_erased_poly_externs(ir)  # item 388, stage 6
    _refuse_holes(ir)
    _refuse_deferred_emissions(ir)
    _refuse_validated_emissions(ir)
    _refuse_codec(ir)
    _refuse_ui_transaction_units(ir)

    _refuse_fault_tests(ir)
    _refuse_skip_tests(ir)

    _refuse_lifecycle_tests(ir.get("tests") or [])
    version = ir.get("ir_version")
    if version == 1 or version == 2:
        modules = _emit_v1(ir, record=record)
    elif version == 3:
        modules = _emit_v3(ir, record=record)
    else:
        raise EmitError(f"unsupported ir_version {version!r} (expected 1, 2, or 3)")
    # item 432(b). `prune=False` is for a caller that splices more functions in
    # afterwards -- the canonical boundary does, and its wrappers call helpers
    # no core export reaches -- and that caller sweeps the assembled module
    # itself.
    if prune:
        modules = {name: prune_unreachable_funcs(wat)
                   for name, wat in modules.items()}
    return modules



def _utf8_pair_refusal(method: str) -> str:
    """The by-name refusal for the UTF-8 pair (issue #3540): `Bytes.text()` and
    `Str.bytes()` lower on py and ts, and this tier says so in one sentence
    rather than as an unknown builtin."""
    receiver = "Bytes" if method == "text" else "Str"
    return (f"`{receiver}.{method}()` does not lower on the wasm tier; it "
            f"lowers on py and ts only (issue #3540)")


if __name__ == "__main__":
    import json
    import pathlib
    import sys

    args = [a for a in sys.argv[1:] if a != "--record"]
    record = "--record" in sys.argv[1:]
    ir_path, out_dir = args[0], pathlib.Path(args[1] if len(args) > 1 else ".")
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(ir_path, encoding="utf-8") as handle:
        modules = emit(json.load(handle), record=record)
    for name, wat in modules.items():
        (out_dir / f"{name}.wat").write_text(wat, encoding="utf-8")
        print(f"wrote {out_dir / (name + '.wat')}")
